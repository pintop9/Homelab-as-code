#!/usr/bin/env bash
# ==============================================================================
#  install-pi-runner.sh: a GitHub Actions runner on the Pi, so every PR that touches
#  the bot runs its tests on the Pi itself (same Python, same library versions as
#  the live bot). Workflow: .github/workflows/bot-pi-test.yml
#  PRs that touch Pi-hole are tested there too (.github/workflows/pihole-pi-test.yml):
#  the PR's Pi-hole runs as a throwaway container on spare ports (scripts/ci/pihole-test.sh).
#  The crucial checks that must run while the PC is off run here as well: `scripts`
#  (.github/workflows/pi-checks.yml) and picc's tests (.github/workflows/picc-check.yml).
#  While the PC is away (PC_CI=off), the PC's helm, terraform and compile checks of a PR run here too.
#  The merge gate has its own runner and user: scripts/ci/install-pi-gate-runner.sh.
#
#  Usage (on the Pi, from the repo folder):
#      sudo bash scripts/ci/install-pi-runner.sh             install / re-register
#      sudo bash scripts/ci/install-pi-runner.sh --refresh   re-copy the bot's library versions, the
#                                                            Pi-hole test and its unit / polkit rule
#      sudo bash scripts/ci/install-pi-runner.sh --remove    stop and unregister
#
#  How it's locked down:
#  - runs as its own user "ghrunner": no sudo, not in the docker group, can't read
#    your home folder, so it never sees the bot's .env, tokens or state files
#  - it never touches the live bot or its venv; tests run in ~ghrunner's own venv
#  - the repo is private, and a root-owned hook (/etc/gsbot-ci/job-started.sh, set in the
#    service, not in any workflow) refuses fork PRs and every workflow but bot-pi-test.yml,
#    pihole-pi-test.yml, pi-checks.yml, picc-check.yml, and checks.yml / bot-check.yml (the PC's
#    helm, terraform and compile checks, sent here only while the PC is away: PC_CI=off)
#  - Pi-hole test: ghrunner may only START pihole-ci-test@<name>.service (a polkit rule); that
#    unit runs root's own copy /etc/gsbot-ci/pihole-test.sh on the request the job wrote to
#    /var/lib/pihole-ci/<name>.env (image + FTLCONF_* only, strictly checked, never a port,
#    volume, flag or shell); the result goes to /var/log/pihole-ci/<name>.log (ghrunner reads it).
#    Each run picks its own <name>, so a cancelled run's test is never read as the next one's
#    (logs older than 7 days are deleted)
#  - one job at a time, 1 GB memory cap, 15 min max
#  - first in line for the CPU: the runner and the Pi-hole test run in their own top-level slice
#    (pitests.slice, CPUWeight=400; the offsite box copies' pidownloads.slice has 200, everything else
#    the default 100). On 2026-12-23 the bot tests timed out at a load of 17 while Jellyfin pulled
#    images out of new episodes; the owner's order is tests first, downloads second, the rest after.
#    The name has no dash on purpose: "pi-tests.slice" would sit inside "pi.slice" and only
#    outweigh its own siblings there.
#  - root only writes to /etc/gsbot-ci and never runs a script from ghrunner's folders
#  - network: a firewall rule for ghrunner's user id (gsbot-ci-netguard.service) lets it reach
#    the internet and DNS (port 53) only: never this Pi's own services (Pi-hole admin, qBittorrent,
#    Jackett, Postgres, ...), the router, other LAN machines or Tailscale. If the rule can't be
#    applied, the runner doesn't start. One hole: 127.0.0.1 TCP ports 47800-47899, which nothing
#    else on the Pi may listen on (checked here), for tests that start their own little server
#  - uv (scripts/ci/install-uv.sh, root-owned) so jobs run the same commands as on the PC
#  - disk: the runner's service is sandboxed: it sees only its own home of all of /home, nothing
#    under /mnt /media /storage /srv /opt (app data, media, tokens), can write only its home and
#    the Pi-hole spool, and can't see other users' processes
#  - the account: no login shell, refused by SSH (an sshd drop-in), no cron or at jobs, in no
#    admin group (sudo, docker, adm, ...)
#  --refresh re-applies all of this and restarts the runner (a job that is running is cancelled)
#  - automatic refresh: a merge that changes scripts/ci/ makes scripts/pi-deploy.sh start
#    gsbot-ci-refresh.service (root), which waits until no test is running and then runs --refresh
#    (scripts/ci/refresh-runner.sh). The deploy's user may start that one unit and nothing else
#    (/etc/sudoers.d/gsbot-ci-refresh). Install or --refresh once by hand to set it up.
#
#  You need a one-time registration token: GitHub → the repo → Settings → Actions →
#  Runners → New self-hosted runner → copy the token after "--token". It's asked
#  for without echo and isn't stored.
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }
REPO_URL="https://github.com/your-github-user/homelab-as-code"
RUSER=ghrunner
RHOME=/home/$RUSER
RDIR=$RHOME/actions-runner
NAME="pi-$(hostname)"
CFG=/etc/gsbot-ci                 # root-owned, read-only for ghrunner: the bot's library list
UNIT=gsbot-ci-runner.service      # our own unit; root never runs scripts from ghrunner's folders
MODE=install
for a in "$@"; do
  case "$a" in
    --refresh) MODE=refresh ;;
    --remove) MODE=remove ;;
    -h|--help) sed -n '2,51p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BOT="$ROOT/scripts/gsbot"
BOT_PY="$BOT/venv/bin/python"

token() { local t; read -rsp "Runner token (GitHub → Settings → Actions → Runners → New self-hosted runner): " t; echo >&2; t="${t//[$'\r\n\t ']/}"; [[ -n "$t" ]] || { echo "✘ no token" >&2; exit 1; }; printf %s "$t"; }

as_runner() { sudo -u $RUSER -H bash -c 'cd "$1" && shift && "$@"' _ "$RDIR" "$@"; }

PH_UNIT=pihole-ci-test@.service
PH_RULE=/etc/polkit-1/rules.d/50-pihole-ci-test.rules
NG_UNIT=gsbot-ci-netguard.service           # ghrunner's firewall rule (step 1b)
SSHD_DROPIN=/etc/ssh/sshd_config.d/50-gsbot-ci-runner.conf
TESTS_SLICE=pitests.slice         # top-level: its weight counts against system.slice and user.slice
RF_UNIT=gsbot-ci-refresh.service             # the automatic --refresh after a merge (2b)
RF_SUDOERS=/etc/sudoers.d/gsbot-ci-refresh
if [[ $MODE == remove ]]; then
  systemctl stop "$RF_UNIT" 2>/dev/null || true   # a waiting refresh would re-install everything when it wakes
  systemctl disable --now "$UNIT" 2>/dev/null || true
  systemctl disable --now "$NG_UNIT" 2>/dev/null || true
  rm -f "/etc/systemd/system/$NG_UNIT" "$CFG/netguard.sh"
  if [[ -f $SSHD_DROPIN ]]; then rm -f "$SSHD_DROPIN"; sshd -t 2>/dev/null && systemctl reload ssh 2>/dev/null || true; fi
  # Stop any per-run test instances before removing their template unit.
  mapfile -t PH_INSTANCES < <(systemctl list-units --all --type=service 'pihole-ci-test@*.service' --no-legend --plain | awk '{print $1}')
  if ((${#PH_INSTANCES[@]})); then systemctl stop "${PH_INSTANCES[@]}" 2>/dev/null || true; fi
  rm -f "/etc/systemd/system/$UNIT" "/etc/systemd/system/$PH_UNIT" "$PH_RULE" "$CFG/pihole-test.sh"
  rm -f "/etc/systemd/system/$TESTS_SLICE"
  rm -f "/etc/systemd/system/$RF_UNIT" "$RF_SUDOERS"
  rm -rf /var/lib/pihole-ci /var/log/pihole-ci
  systemctl daemon-reload
  systemctl reset-failed 'pihole-ci-test@*.service' 2>/dev/null || true
  if [[ -f $RDIR/.runner ]]; then T=$(token); as_runner ./config.sh remove --token "$T" || true; fi
  echo "✔ runner removed (user $RUSER and $RHOME kept; delete with: sudo userdel -r $RUSER)"; exit 0
fi

# 1) the bot's exact library versions, for the test venv (read here as root, so ghrunner needs no access)
[[ -x "$BOT_PY" ]] || { echo "✘ no bot venv at $BOT/venv (scripts/gsbot/README.md → 1))"; exit 1; }
id $RUSER >/dev/null 2>&1 || useradd --create-home --shell /usr/sbin/nologin $RUSER
chmod 700 "$RHOME"
# the account itself: no login shell, no password, in no admin group, no cron/at, refused by SSH.
# A job could otherwise leave a crontab or an authorized_keys behind and run outside the sandbox.
usermod -s /usr/sbin/nologin $RUSER; passwd -l $RUSER >/dev/null 2>&1 || true
for g in sudo docker adm disk lxd wheel shadow netdev video gpio i2c spi; do
  if id -nG $RUSER | tr ' ' '\n' | grep -qx "$g"; then gpasswd -d $RUSER "$g" >/dev/null && echo "✔ $RUSER removed from group $g"; fi
done
for f in /etc/cron.deny /etc/at.deny; do grep -qsx $RUSER "$f" || echo $RUSER >> "$f"; done
if [[ -d /etc/ssh/sshd_config.d ]] && command -v sshd >/dev/null; then
  printf '# scripts/ci/install-pi-runner.sh: the CI runner account never logs in over SSH\nDenyUsers %s\n' $RUSER > "$SSHD_DROPIN.new"
  chmod 644 "$SSHD_DROPIN.new"; mv -f "$SSHD_DROPIN.new" "$SSHD_DROPIN"
  # never leave a config that sshd rejects (that would lock you out at the next restart)
  if sshd -t 2>/dev/null; then systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
  else rm -f "$SSHD_DROPIN"; echo "⚠ sshd rejected the DenyUsers drop-in; removed it, SSH config unchanged"; fi
fi
if grep -qsE '^[[:space:]]*Include[[:space:]]+/etc/ssh/sshd_config\.d' /etc/ssh/sshd_config; then :
elif [[ -f $SSHD_DROPIN ]]; then echo "⚠ /etc/ssh/sshd_config doesn't include sshd_config.d/: add 'DenyUsers $RUSER' there yourself"; fi
echo "✔ $RUSER: no login shell, no SSH, no cron/at, no admin groups"
# written by root only under $CFG (root:ghrunner 750), never into ghrunner's home, so a job
# can't plant a symlink there that root would follow
install -d -o root -g $RUSER -m 750 "$CFG"
"$BOT_PY" -m pip freeze --exclude-editable > "$CFG/.req.new"
"$BOT_PY" -c 'import sys; print(sys.version.split()[0])' > "$CFG/.ver.new"
chgrp $RUSER "$CFG/.req.new" "$CFG/.ver.new"; chmod 640 "$CFG/.req.new" "$CFG/.ver.new"
mv -f "$CFG/.req.new" "$CFG/bot-requirements.txt"; mv -f "$CFG/.ver.new" "$CFG/bot-python-version"
echo "✔ $(wc -l < "$CFG/bot-requirements.txt") bot libraries copied (Python $(cat "$CFG/bot-python-version"))"
# runner-side gate, outside anything a PR can edit: before every job the runner runs this
# root-owned hook; it refuses fork PRs and any workflow but the Pi's own test workflows
cat > "$CFG/job-started.sh" <<'HOOKEOF'
#!/usr/bin/env bash
# install-pi-runner.sh: runs before every job on the Pi runner (ACTIONS_RUNNER_HOOK_JOB_STARTED)
set -euo pipefail
case "${GITHUB_WORKFLOW_REF:-}" in
  "$GITHUB_REPOSITORY/.github/workflows/bot-pi-test.yml@"*) ;;
  "$GITHUB_REPOSITORY/.github/workflows/pihole-pi-test.yml@"*) ;;
  "$GITHUB_REPOSITORY/.github/workflows/pi-checks.yml@"*) ;;
  "$GITHUB_REPOSITORY/.github/workflows/picc-check.yml@"*) ;;
  # the PC's checks, only while the PC is away (PC_CI=off sends them here)
  "$GITHUB_REPOSITORY/.github/workflows/checks.yml@"*) ;;
  "$GITHUB_REPOSITORY/.github/workflows/bot-check.yml@"*) ;;
  *) echo "Pi runner: refused, only bot-pi-test.yml, pihole-pi-test.yml, pi-checks.yml, picc-check.yml, checks.yml and bot-check.yml may run here (got '${GITHUB_WORKFLOW_REF:-?}')"; exit 1 ;;
esac
case "${GITHUB_EVENT_NAME:-}" in
  pull_request)
    head=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pull_request"]["head"]["repo"]["full_name"])' "$GITHUB_EVENT_PATH")
    [[ "$head" == "$GITHUB_REPOSITORY" ]] || { echo "Pi runner: refused, PR from a fork ($head)"; exit 1; } ;;
  workflow_dispatch) ;;
  *) echo "Pi runner: refused event '$GITHUB_EVENT_NAME'"; exit 1 ;;
esac
HOOKEOF
chown root:$RUSER "$CFG/job-started.sh"; chmod 750 "$CFG/job-started.sh"

# Pi-hole test for PRs: root's own copy of the test (never run from ghrunner's folders), a
# spool folder for the job's request, a log it can read, and a unit only ghrunner may start
install -o root -g $RUSER -m 750 "$ROOT/scripts/ci/pihole-test.sh" "$CFG/pihole-test.sh"
install -d -o root -g $RUSER -m 770 /var/lib/pihole-ci
install -d -o root -g $RUSER -m 750 /var/log/pihole-ci
cat > /etc/systemd/system/$PH_UNIT <<UNITEOF
[Unit]
Description=Pi-hole test of a PR's definition on spare ports (scripts/ci/install-pi-runner.sh)
After=docker.service
Wants=docker.service
# one instance per run: once it ends, systemd forgets it even when the test failed (the
# workflow already has the result from systemctl start and the log), so a PR whose Pi-hole
# change didn't pass doesn't leave a "failed" unit on the Pi for good
CollectMode=inactive-or-failed

[Service]
Type=oneshot
# one instance per run (%i, picked by the workflow): its own request and its own log
ExecStartPre=-/usr/bin/find /var/log/pihole-ci -maxdepth 1 -name '*.log' -mtime +7 -delete
# root's copy; the request is read without following links and checked line by line
ExecStart=$CFG/pihole-test.sh --request /var/lib/pihole-ci/%i.env
StandardOutput=truncate:/var/log/pihole-ci/%i.log
StandardError=inherit
Environment=DOCKER_CONFIG=$CFG/no-docker-config
TimeoutStartSec=15min
Slice=$TESTS_SLICE
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
UNITEOF
command -v pkaction >/dev/null || apt-get install -y -qq polkitd >/dev/null
install -d -m 755 "$(dirname "$PH_RULE")"
cat > "$PH_RULE" <<RULEEOF
// scripts/ci/install-pi-runner.sh: the Pi runner ($RUSER) may START pihole-ci-test@<name>.service,
// nothing else (no stop, restart, enable, other units)
polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.systemd1.manage-units" &&
        subject.user == "$RUSER" &&
        action.lookup("verb") == "start" &&
        /^pihole-ci-test@[A-Za-z0-9_-]+\.service$/.test(action.lookup("unit") || "")) {
        return polkit.Result.YES;
    }
});
RULEEOF
chmod 644 "$PH_RULE"
systemctl daemon-reload
# instances left "failed" by runs from before CollectMode
systemctl reset-failed 'pihole-ci-test@*.service' 2>/dev/null || true
systemctl try-reload-or-restart polkit.service 2>/dev/null || true
echo "✔ Pi-hole test installed: $CFG/pihole-test.sh, $PH_UNIT (startable by $RUSER only)"

# 1b) network: everything ghrunner's processes send to a private, loopback, link-local, CGNAT
# (Tailscale) or multicast IPv4 address is refused, and all of IPv6 (a home network's IPv6 addresses
# are public, so the Pi and the LAN can't be told apart from the internet there), except DNS
# (port 53). The internet stays open over IPv4 (GitHub, PyPI; clients fall back to it at once). It matches the user id, so it holds for every process ghrunner starts, in or out
# of the service, and touches no other user's traffic (Pi-hole, Docker and the bot are unaffected).
# The same rule covers the merge gate's user (ghgate, install-pi-gate-runner.sh) once it exists.
# One hole: 127.0.0.1 TCP ports $CI_PORTS, for tests that start their own server (checked below:
# nothing else may listen there). The test server runs as ghrunner too, so its answers (from those
# ports back to the client's random port) pass this chain as well: they're let through only as the
# reply half of a connection made to those ports, so a socket bound there can't open new ones.
CI_PORTS=47800:47899
cat > "$CFG/netguard.sh" <<'NGEOF'
#!/usr/bin/env bash
# install-pi-runner.sh: the CI runners' firewall rule (gsbot-ci-netguard.service). apply | remove | check
set -euo pipefail
C=GSBOT-CI
USERS=(); for u in ghrunner ghgate; do id "$u" >/dev/null 2>&1 && USERS+=("$u"); done
V4=(0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16 224.0.0.0/4 240.0.0.0/4)
V6=(::/0)    # all of IPv6: the Pi's and the LAN's global addresses included
have6() { [[ -e /proc/net/if_inet6 ]]; }
apply() {   # $1 = iptables or ip6tables, then the ranges to refuse
  local t=$1; shift
  $t -w -N $C 2>/dev/null || true
  $t -w -F $C
  $t -w -A $C -p udp --dport 53 -j RETURN
  $t -w -A $C -p tcp --dport 53 -j RETURN
  if [[ $t == iptables ]]; then
    $t -w -A $C -d 127.0.0.1 -p tcp --dport @CI_PORTS@ -j RETURN
    $t -w -A $C -s 127.0.0.1 -d 127.0.0.1 -p tcp --sport @CI_PORTS@ -m conntrack --ctstate ESTABLISHED --ctdir REPLY -j RETURN
  fi
  local n; for n in "$@"; do $t -w -A $C -d "$n" -j REJECT; done
  local u; for u in "${USERS[@]}"; do
    $t -w -C OUTPUT -m owner --uid-owner "$u" -j $C 2>/dev/null || $t -w -I OUTPUT 1 -m owner --uid-owner "$u" -j $C
  done
}
remove() { local t=$1 u; for u in ghrunner ghgate; do id "$u" >/dev/null 2>&1 || continue
             while $t -w -D OUTPUT -m owner --uid-owner "$u" -j $C 2>/dev/null; do :; done; done
           $t -w -F $C 2>/dev/null || true; $t -w -X $C 2>/dev/null || true; }
check() { local t=$1 u; for u in "${USERS[@]}"; do $t -w -C OUTPUT -m owner --uid-owner "$u" -j $C 2>/dev/null || return 1; done; }
case "${1:-}" in
  apply)  apply iptables "${V4[@]}"; if have6; then apply ip6tables "${V6[@]}"; fi ;;
  remove) remove iptables; command -v ip6tables >/dev/null && remove ip6tables; exit 0 ;;
  check)  check iptables && { ! have6 || check ip6tables; } ;;
  *) echo "usage: $0 apply|remove|check"; exit 2 ;;
esac
NGEOF
sed -i "s/@CI_PORTS@/$CI_PORTS/g" "$CFG/netguard.sh"
chown root:root "$CFG/netguard.sh"; chmod 700 "$CFG/netguard.sh"
# the hole above is only safe while nothing but a test listens there
if command -v ss >/dev/null; then
  taken=$(ss -ltnpH "( sport >= :${CI_PORTS%%:*} and sport <= :${CI_PORTS##*:} )" 2>/dev/null || true)
  if [[ -n "$taken" ]]; then
    echo "✘ something already listens on TCP ${CI_PORTS/:/-}, which the runner may reach for its tests:"
    printf '%s\n' "$taken"; echo "  Move that service to another port, then run this again."; exit 1
  fi
fi
command -v iptables >/dev/null || { echo "✘ iptables not found (Docker installs it); can't limit the runner's network"; exit 1; }
cat > /etc/systemd/system/$NG_UNIT <<UNITEOF
[Unit]
Description=Firewall rule for the CI runner user $RUSER: internet and DNS only (scripts/ci/install-pi-runner.sh)
After=network-pre.target docker.service
Before=$UNIT

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$CFG/netguard.sh apply
ExecStop=$CFG/netguard.sh remove

[Install]
WantedBy=multi-user.target
UNITEOF
systemctl daemon-reload
systemctl enable $NG_UNIT >/dev/null 2>&1
# the runner stops first, so no job runs while the rule is taken down and put back
systemctl stop $UNIT 2>/dev/null || true
# already running: re-apply in place, so a job on the gate runner (which Requires= this unit) isn't
# cancelled by a restart
if systemctl is-active --quiet $NG_UNIT; then "$CFG/netguard.sh" apply; else systemctl restart $NG_UNIT; fi
"$CFG/netguard.sh" check || { echo "✘ the runner's firewall rule isn't in place: journalctl -u $NG_UNIT"; exit 1; }
# proof, both ways: root reaches this Pi's SSH, ghrunner doesn't; ghrunner still reaches GitHub
# shellcheck disable=SC2016  # $1/$2 expand in the inner bash
probe() { timeout 6 bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "$1" "$2" 2>/dev/null; }
# shellcheck disable=SC2016
probe_as() { runuser -u $RUSER -- timeout 6 bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "$1" "$2" 2>/dev/null; }
if probe 127.0.0.1 22; then
  if probe_as 127.0.0.1 22; then echo "✘ $RUSER can still reach 127.0.0.1:22; the firewall rule isn't working"; exit 1; fi
  echo "✔ $RUSER can't reach this Pi's own services or the LAN (checked on 127.0.0.1:22)"
fi
# the same over the Pi's own public IPv6 address, if it has one
v6=$(ip -6 -o addr show scope global 2>/dev/null | awk '{sub(/\/.*/, "", $4); print $4; exit}')
if [[ -n "$v6" ]] && probe "$v6" 22; then
  if probe_as "$v6" 22; then echo "✘ $RUSER can still reach [$v6]:22; the IPv6 rule isn't working"; exit 1; fi
  echo "✔ $RUSER can't reach this Pi over IPv6 either (checked on [$v6]:22)"
fi
# and the hole works: a test server run by ghrunner on a CI port answers ghrunner's own client
ci_port=$(( ${CI_PORTS%%:*} + RANDOM % (${CI_PORTS##*:} - ${CI_PORTS%%:*} + 1) ))
if runuser -u $RUSER -- timeout 10 python3 -I -c '
import socket, sys, threading
srv = socket.create_server(("127.0.0.1", int(sys.argv[1])))
threading.Thread(target=lambda: srv.accept()[0].sendall(b"ok"), daemon=True).start()
c = socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=5)
sys.exit(0 if c.recv(2) == b"ok" else 1)' "$ci_port" 2>/dev/null; then
  echo "✔ $RUSER's tests can run their own server on 127.0.0.1 (checked on port $ci_port)"
else
  echo "⚠ a test server on 127.0.0.1:$ci_port didn't answer $RUSER; the webhook and offsite box tests will time out"
fi
probe_as github.com 443 && echo "✔ $RUSER still reaches github.com" \
  || echo "⚠ $RUSER can't reach github.com:443 (DNS or internet?); the runner needs it"

# 1c) uv, root-owned, for the jobs that run the same commands as on the PC (pi-checks.yml, picc-check.yml)
bash "$ROOT/scripts/ci/install-uv.sh"

# 2a) the runner's service: sandboxed (see the header). Written on install and on --refresh.
write_tests_slice() {   # tests first: four times the CPU share of an ordinary service when the Pi is busy
  printf '%s\n' "# scripts/ci/install-pi-runner.sh: the Pi's tests come first (see its header)" \
    "[Unit]" "Description=The Pi's CI tests (first in line for the CPU)" \
    "[Slice]" "CPUWeight=400" "IOWeight=400" > "/etc/systemd/system/$TESTS_SLICE"
}
write_runner_unit() {
  write_tests_slice
  cat > /etc/systemd/system/$UNIT <<UNITEOF
[Unit]
Description=GitHub Actions runner for the bot's tests (scripts/ci/install-pi-runner.sh)
After=network-online.target $NG_UNIT
Wants=network-online.target
# no firewall rule, no runner
Requires=$NG_UNIT

[Service]
User=$RUSER
WorkingDirectory=$RDIR
ExecStart=$RDIR/run.sh
Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED=$CFG/job-started.sh
Restart=always
RestartSec=15
Slice=$TESTS_SLICE
NoNewPrivileges=yes
MemoryMax=1G
TasksMax=512
UMask=0077
# disk: read-only system, only its own home of /home, none of the app data, media or other homes
ProtectSystem=strict
ProtectHome=tmpfs
BindPaths=$RHOME
ReadWritePaths=/var/lib/pihole-ci
InaccessiblePaths=-/mnt -/media -/storage -/srv -/opt
PrivateTmp=yes
PrivateDevices=yes
# processes: other users' processes (and their command lines) are hidden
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
  systemctl daemon-reload
}

# 2b) the automatic refresh: pi-deploy.sh (running as the repo's owner) may start this one unit,
# nothing else, when a merge changes scripts/ci/. Root runs it from the checkout, as it runs this
# script by hand; the owner is already in the docker group (scripts/install-auto-update.sh), so
# this gives that account nothing it couldn't do already. The ghrunner account can't see the
# checkout (ProtectHome above).
write_refresh_unit() {
  local owner systemctl_bin
  owner=$(stat -c %U "$ROOT"); systemctl_bin=$(command -v systemctl)
  cat > /etc/systemd/system/$RF_UNIT <<UNITEOF
[Unit]
Description=Refresh the Pi's CI runner once no test is running (scripts/ci/refresh-runner.sh)
After=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash $ROOT/scripts/ci/refresh-runner.sh
# waits up to 40 min for a running test, then the refresh itself
TimeoutStartSec=50min
Nice=10
UNITEOF
  systemctl daemon-reload
  if [[ "$owner" == root ]]; then rm -f "$RF_SUDOERS"; echo "✔ automatic refresh unit $RF_UNIT (the repo is root's, no sudo rule needed)"; return 0; fi
  printf '# scripts/ci/install-pi-runner.sh: the deploy may start the runner refresh, nothing else\n%s ALL=(root) NOPASSWD: %s start --no-block %s\n' \
    "$owner" "$systemctl_bin" "$RF_UNIT" > "$RF_SUDOERS.new"
  chmod 440 "$RF_SUDOERS.new"
  if visudo -cf "$RF_SUDOERS.new" >/dev/null; then mv -f "$RF_SUDOERS.new" "$RF_SUDOERS"
    echo "✔ automatic refresh: a merge that changes scripts/ci/ refreshes the runner once it's idle"
  else rm -f "$RF_SUDOERS.new"; echo "⚠ sudo rule for $owner rejected by visudo; automatic refresh off, refresh by hand"; fi
}

if [[ $MODE == refresh ]]; then
  write_refresh_unit
  # the merge gate's runner shares the firewall rule and uv; re-apply its own lockdown too
  if [[ -f /etc/systemd/system/gsbot-ci-gate-runner.service ]]; then
    bash "$ROOT/scripts/ci/install-pi-gate-runner.sh" --refresh || echo "⚠ the gate runner's refresh failed; run: sudo bash scripts/ci/install-pi-gate-runner.sh --refresh"
  fi
  echo "✔ the test venv is rebuilt on the next run (it follows the list's hash)"
  if [[ -f $RDIR/.runner ]]; then
    write_runner_unit
    systemctl restart $UNIT; sleep 3
    if systemctl is-active --quiet $UNIT; then echo "✔ runner restarted with the sandboxed service"
    else echo "✘ runner service isn't running: journalctl -u $UNIT"; exit 1; fi
  fi
  exit 0
fi

# 2) the runner itself (latest release, checksum checked)
case "$(uname -m)" in aarch64) ARCH=arm64 ;; armv7l) ARCH=arm ;; x86_64) ARCH=x64 ;; *) echo "✘ unsupported $(uname -m)"; exit 1 ;; esac
if [[ ! -x $RDIR/run.sh ]]; then
  REL=$(curl -fsSL https://api.github.com/repos/actions/runner/releases/latest)
  # version + sha256 of our file: the asset's own digest, else the hash GitHub lists in the release notes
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
  TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT      # root-owned until the checks and root steps are done
  curl -fsSL -o "$TMP/runner.tgz" "https://github.com/actions/runner/releases/download/v$VER/$FILE"
  echo "$SUM  $TMP/runner.tgz" | sha256sum -c - >/dev/null || { echo "✘ checksum mismatch, not installed"; exit 1; }
  echo "✔ runner $VER downloaded, sha256 matches GitHub's published hash"
  mkdir "$TMP/r" && tar xzf "$TMP/runner.tgz" -C "$TMP/r"
  # the runner's .NET libraries, from apt directly. (GitHub's installdependencies.sh only knows
  # fixed libicu versions and fails on newer Raspberry Pi OS / Debian 13, which ships libicu76+.)
  apt-get update -qq
  apt-get install -y -qq libicu-dev libkrb5-3 zlib1g >/dev/null
  apt-get install -y -qq libssl3t64 >/dev/null 2>&1 || apt-get install -y -qq libssl3 >/dev/null
  apt-get install -y -qq liblttng-ust1t64 >/dev/null 2>&1 || apt-get install -y -qq liblttng-ust1 >/dev/null 2>&1 || true
  ldconfig -p | grep -q 'libicuuc\.so' || { echo "✘ libicu didn't install (apt-get install libicu-dev)"; exit 1; }
  echo "✔ runner libraries installed ($(ldconfig -p | grep -o 'libicuuc\.so\.[0-9]*' | head -1))"
  rm -rf "$RDIR"; cp -a "$TMP/r" "$RDIR"; chown -R $RUSER: "$RDIR"
fi
apt-get install -y -qq python3-venv >/dev/null

# 3) register (labels: self-hosted, linux, ARM64, pi) and run as a service
if [[ ! -f $RDIR/.runner ]]; then
  T=$(token)
  as_runner ./config.sh --unattended --url "$REPO_URL" --token "$T" --name "$NAME" --labels pi --replace
fi
write_runner_unit
write_refresh_unit
systemctl enable --now $UNIT >/dev/null 2>&1; sleep 3
systemctl is-active --quiet $UNIT && echo "✔ runner '$NAME' is running ($UNIT)" || { echo "✘ runner service isn't running: journalctl -u $UNIT"; exit 1; }
echo "  It shows under GitHub → Settings → Actions → Runners. PRs that touch scripts/gsbot or Pi-hole now run there."
echo "  After you upgrade the bot's libraries: sudo bash $0 --refresh (a merge that changes scripts/ci/ does it by itself)"
