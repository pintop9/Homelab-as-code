#!/usr/bin/env bash
# ==============================================================================
#  install-pc-runner.sh: a GitHub Actions runner on the Hermes PC (WSL or native Linux, where minikube runs), so
#  .github/workflows/hermes-health.yml can check Hermes after each deploy and every hour and tell
#  you on Telegram when it's down. The Pi's runner can't: its firewall blocks the LAN on purpose.
#
#  Usage (inside WSL, or on the PC's Linux: Omarchy/Ubuntu or Arch/Omarchy; repo folder):
#      sudo bash hermes/ci/install-pc-runner.sh            install / re-register
#      sudo bash hermes/ci/install-pc-runner.sh --refresh  re-write the hook and the service
#      sudo bash hermes/ci/install-pc-runner.sh --remove   stop and unregister
#
#  How it's locked down:
#  - only hermes-health.yml from main runs here: a root-owned hook (/etc/hermes-ci/job-started.sh,
#    set in the service, not in any workflow) refuses every other workflow, every other branch and
#    every pull request. The workflow has no pull_request trigger either, so PR code never runs here
#  - runs as its own user "hermesci": no sudo, no docker, no kubeconfig, can't read your home folder.
#    It reads Hermes only the way the Pi's bot does: hermes-status (names and states) and A2A,
#    both on WSL's own ports (native Linux: this PC's LAN address, :8084 and :8083), so it can't
#    change the cluster
#  - one job at a time, nice 10, idle IO, 512 MB memory cap, read-only system
#  - it can fix Hermes's model link but nothing else: a root helper (hermes/ci/hermes-heal.sh, copied
#    to /usr/local/libexec/hermes-heal) listens on /run/hermes-heal.sock, which only group hermesci
#    can open, and takes one word: relay (restart hermes-ollama-relay), redirect (restart
#    hermes-ollama-redirect), ollama (start the 'Hermes Ollama' task on Windows), or on native Linux
#    host (restart ollama.service). Each at most once per 10 min. --refresh installs or updates it
#    (the bot's /steps runs --refresh from a checked, root-only copy, never your checkout, with these files:)
# pc-steps-needs: hermes/ci/hermes-heal.sh hermes/ci/os.sh
#
#  You need a one-time registration token: GitHub → the repo → Settings → Actions → Runners →
#  New self-hosted runner → copy the token after "--token". It's asked for without echo, not stored.
# ==============================================================================
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }
# what kind of Linux this is (WSL or not, apt or pacman): read from the OS, see os.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/os.sh"
REPO_URL="https://github.com/your-github-user/homelab-as-code"
RUSER=hermesci
RHOME=/home/$RUSER
RDIR=$RHOME/actions-runner
NAME="hermes-pc-$(hostname)"
LABEL=hermes-pc
CFG=/etc/hermes-ci
UNIT=hermes-ci-runner.service
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
HEAL_BIN=/usr/local/libexec/hermes-heal
MODE=install
for a in "$@"; do
  case "$a" in
    --refresh) MODE=refresh ;;
    --remove) MODE=remove ;;
    -h|--help) sed -n '2,28p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done

token() { local t; read -rsp "Runner token (GitHub → Settings → Actions → Runners → New self-hosted runner): " t; echo >&2; t="${t//[$'\r\n\t ']/}"; [[ -n "$t" ]] || { echo "✘ no token" >&2; exit 1; }; printf %s "$t"; }
as_runner() { sudo -u $RUSER -H bash -c 'cd "$1" && shift && "$@"' _ "$RDIR" "$@"; }

if [[ $MODE == remove ]]; then
  systemctl disable --now "$UNIT" hermes-heal.socket 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT" /etc/systemd/system/hermes-heal.socket /etc/systemd/system/hermes-heal@.service \
    "$HEAL_BIN" "$CFG/heal.conf"; systemctl daemon-reload
  if [[ -f $RDIR/.runner ]]; then T=$(token); as_runner ./config.sh remove --token "$T" || true; fi
  echo "✔ runner removed (user $RUSER and $RHOME kept; delete with: sudo userdel -r $RUSER)"; exit 0
fi

[[ -d /run/systemd/system ]] || { (( IS_WSL )) && echo "✘ systemd is off in WSL (hermes/wsl/install.ps1 turns it on)" || echo "✘ needs systemd"; exit 1; }
# where Hermes answers: WSL forwards it to its own ports; natively hermes-status and hermes-a2a listen
# on this PC's LAN address (hermes/install.sh), which the Pi's bot uses too
if (( IS_WSL )); then
  STATUS_URL=http://127.0.0.1:18084 A2A_URL=http://127.0.0.1:18083
else
  LAN=$(lan_ip); [[ -n $LAN ]] || { echo "✘ no route to the Pi (${PI_HOST:-192.168.1.3}): can't tell this PC's LAN address"; exit 1; }
  STATUS_URL=http://$LAN:8084 A2A_URL=http://$LAN:8083
fi
command -v python3 >/dev/null || { echo "✘ python3 missing"; exit 1; }

# 1) the account: no login shell, no password, in no admin group
id $RUSER >/dev/null 2>&1 || useradd --create-home --shell /usr/sbin/nologin $RUSER
usermod -s /usr/sbin/nologin $RUSER; passwd -l $RUSER >/dev/null 2>&1 || true
chmod 700 "$RHOME"
for g in sudo docker adm disk wheel shadow kvm libvirt; do
  if id -nG $RUSER | tr ' ' '\n' | grep -qx "$g"; then gpasswd -d $RUSER "$g" >/dev/null && echo "✔ $RUSER removed from group $g"; fi
done
echo "✔ $RUSER: no login shell, no admin groups, no docker"

# 2) the gate, outside anything a branch can edit: only main's hermes-health.yml may run
install -d -o root -g $RUSER -m 750 "$CFG"
cat > "$CFG/job-started.sh.new" <<'HOOKEOF'
#!/usr/bin/env bash
# install-pc-runner.sh: runs before every job on the PC runner (ACTIONS_RUNNER_HOOK_JOB_STARTED)
set -euo pipefail
want="$GITHUB_REPOSITORY/.github/workflows/hermes-health.yml@refs/heads/main"
[[ "${GITHUB_WORKFLOW_REF:-}" == "$want" ]] || { echo "PC runner: refused, only $want may run here (got '${GITHUB_WORKFLOW_REF:-?}')"; exit 1; }
[[ "${GITHUB_REF:-}" == refs/heads/main ]] || { echo "PC runner: refused ref '${GITHUB_REF:-?}'"; exit 1; }
case "${GITHUB_EVENT_NAME:-}" in
  schedule|push|workflow_run|workflow_dispatch) ;;
  *) echo "PC runner: refused event '${GITHUB_EVENT_NAME:-?}'"; exit 1 ;;
esac
HOOKEOF
chown root:$RUSER "$CFG/job-started.sh.new"; chmod 750 "$CFG/job-started.sh.new"
mv -f "$CFG/job-started.sh.new" "$CFG/job-started.sh"
echo "✔ hook: only hermes-health.yml from main ($CFG/job-started.sh)"

# 3) the service: sandboxed, light
write_unit() {
  # WSL often links /etc/resolv.conf to /mnt/wsl/resolv.conf: with /mnt hidden the runner can't
  # resolve github.com ("Resource temporarily unavailable"), so keep just that file visible
  local dns; dns=$(readlink -f /etc/resolv.conf || true)
  local keep=""; [[ $dns == /mnt/* ]] && keep="BindReadOnlyPaths=-$dns"
  cat > /etc/systemd/system/$UNIT <<UNITEOF
[Unit]
Description=GitHub Actions runner for Hermes's health check (hermes/ci/install-pc-runner.sh)
After=network-online.target
Wants=network-online.target

[Service]
User=$RUSER
WorkingDirectory=$RDIR
ExecStart=$RDIR/run.sh
Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED=$CFG/job-started.sh
Environment=HERMES_STATUS_URL=$STATUS_URL
Environment=HERMES_A2A_URL=$A2A_URL
Restart=always
RestartSec=15
Nice=10
IOSchedulingClass=idle
NoNewPrivileges=yes
MemoryMax=512M
TasksMax=256
UMask=0077
ProtectSystem=strict
ProtectHome=tmpfs
BindPaths=$RHOME
# WSL mounts the Windows drives under /mnt (C: as /mnt/c): hide them all, the check needs none
TemporaryFileSystem=/mnt:ro
$keep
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
  systemctl daemon-reload
}

# 3b) the model-link fixer: root, one word in, one fixed command out (hermes/ci/hermes-heal.sh)
heal_user() {
  # the WSL user whose systemd runs the relay (hermes/wsl/setup.sh); the one running sudo first
  local u f
  for u in "${SUDO_USER:-}" $(getent passwd | awk -F: '$3 >= 1000 && $3 < 60000 {print $1}'); do
    [[ -n $u && $u != root && $u != "$RUSER" ]] || continue
    f="$(getent passwd "$u" | cut -d: -f6)/.config/systemd/user/hermes-ollama-relay.service"
    [[ -f $f ]] && { echo "$u"; return 0; }
  done
  return 1
}
write_heal() {
  [[ -f $HERE/hermes-heal.sh ]] || { echo "⚠ $HERE/hermes-heal.sh missing: model-link fixer not installed"; return 0; }
  install -D -o root -g root -m 755 "$HERE/hermes-heal.sh" "$HEAL_BIN"
  local hu; hu=$(heal_user || true)
  printf 'HEAL_USER=%s\n' "$hu" > "$CFG/heal.conf.new"
  chown root:root "$CFG/heal.conf.new"; chmod 644 "$CFG/heal.conf.new"; mv -f "$CFG/heal.conf.new" "$CFG/heal.conf"
  cat > /etc/systemd/system/hermes-heal.socket <<SOCKEOF
[Unit]
Description=Hermes model-link fixer for the health check (hermes/ci/install-pc-runner.sh)

[Socket]
ListenStream=/run/hermes-heal.sock
SocketUser=root
SocketGroup=$RUSER
SocketMode=0660
Accept=yes
MaxConnections=2

[Install]
WantedBy=sockets.target
SOCKEOF
  cat > /etc/systemd/system/hermes-heal@.service <<SVCEOF
[Unit]
Description=Hermes model-link fix asked for by the health check

[Service]
ExecStart=$HEAL_BIN
StandardInput=socket
StandardOutput=socket
StandardError=journal
StateDirectory=hermes-heal
TimeoutSec=90
PrivateTmp=yes
SVCEOF
  systemctl daemon-reload
  systemctl enable --now hermes-heal.socket >/dev/null 2>&1 || true
  systemctl restart hermes-heal.socket >/dev/null 2>&1 || true
  if systemctl is-active --quiet hermes-heal.socket; then
    if (( IS_WSL )); then echo "✔ model-link fixer on /run/hermes-heal.sock (relay, redirect, ollama; user ${hu:-none})"
    else echo "✔ model-link fixer on /run/hermes-heal.sock (host: restarts ollama.service)"; fi
  else
    echo "⚠ hermes-heal.socket isn't running: journalctl -u hermes-heal.socket"
  fi
  (( ! IS_WSL )) || [[ -n $hu ]] || echo "⚠ no user with hermes-ollama-relay found (hermes/wsl/setup.sh): the relay can't be restarted"
}

if [[ $MODE == refresh ]]; then
  [[ -f $RDIR/.runner ]] || { echo "✘ not installed yet: run without --refresh"; exit 1; }
  write_unit; write_heal; systemctl restart $UNIT; sleep 3
  systemctl is-active --quiet $UNIT && echo "✔ runner restarted" || { echo "✘ runner isn't running: journalctl -u $UNIT"; exit 1; }
  exit 0
fi

# 4) the runner itself (latest release, checksum checked)
case "$(uname -m)" in x86_64) ARCH=x64 ;; aarch64) ARCH=arm64 ;; *) echo "✘ unsupported $(uname -m)"; exit 1 ;; esac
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
  runner_deps "$TMP/r"   # its .NET libraries (os.sh)
  rm -rf "$RDIR"; cp -a "$TMP/r" "$RDIR"; chown -R $RUSER: "$RDIR"
fi

# 5) register (labels: self-hosted, linux, X64, hermes-pc) and run as a service
if [[ ! -f $RDIR/.runner ]]; then
  T=$(token)
  as_runner ./config.sh --unattended --url "$REPO_URL" --token "$T" --name "$NAME" --labels $LABEL --replace
fi
write_unit
write_heal
systemctl enable --now $UNIT >/dev/null 2>&1; sleep 3
systemctl is-active --quiet $UNIT && echo "✔ runner '$NAME' is running ($UNIT)" || { echo "✘ runner isn't running: journalctl -u $UNIT"; exit 1; }

# 6) can it see Hermes the way the workflow will?
if sudo -u $RUSER curl -fsS -m 10 -o /dev/null "$STATUS_URL/status"; then
  echo "✔ $RUSER reaches hermes-status ($STATUS_URL)"
else
  echo "⚠ $RUSER can't reach hermes-status on $STATUS_URL (is hermes-status.service running? systemctl --user status hermes-status)"
fi
echo "  It shows under GitHub → Settings → Actions → Runners. Try it: Actions → hermes-health → Run workflow (main)."
if (( IS_WSL )); then
  echo "  It runs only while WSL does. Keep WSL up (once, Administrator PowerShell on Windows, repo folder):"
  echo "    powershell -ExecutionPolicy Bypass -File hermes\\wsl\\keep-wsl-running.ps1"
else
  echo "  It runs while $(os_name) is up (name $NAME); WSL on Windows can have one too, same label."
fi
