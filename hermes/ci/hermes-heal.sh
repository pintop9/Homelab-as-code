#!/usr/bin/env bash
# ==============================================================================
#  hermes-heal: fixes one hop of Hermes's model link when the health check asks. Root, but narrow.
#
#  The health check (hermes/ci/hermes-health.py) runs as hermesci with no sudo and NoNewPrivileges,
#  so it can't restart anything itself. install-pc-runner.sh copies this file to
#  /usr/local/libexec/hermes-heal (root-owned: never run from the checkout, which hermesci can write)
#  and adds the socket unit hermes-heal.socket: /run/hermes-heal.sock, mode 0660, group hermesci.
#  Each connection starts hermes-heal@.service with the socket as stdin/stdout.
#
#  It reads one word and runs one fixed command for it; anything else is refused:
#      relay     systemctl --user restart hermes-ollama-relay   (as the user from heal.conf)
#      redirect  systemctl restart hermes-ollama-redirect
#      ollama    schtasks.exe /Run /TN "Hermes Ollama"          (Windows, through WSL interop)
#      host      systemctl restart ollama.service               (native Linux: Ollama runs here)
#  Answer: one line, "ok <what it did>" or "error <why>". The same fix runs at most once per
#  HERMES_HEAL_COOLDOWN seconds (600), so a stuck check can't restart a service in a loop.
#
#  Config: /etc/hermes-ci/heal.conf, root-owned, one line HEAL_USER=<WSL user that runs the relay>.
#  Logs: journalctl -u 'hermes-heal@*'
# ==============================================================================
set -uo pipefail
CONF=${HERMES_HEAL_CONF:-/etc/hermes-ci/heal.conf}
STATE=${STATE_DIRECTORY:-/var/lib/hermes-heal}
COOLDOWN=${HERMES_HEAL_COOLDOWN:-600}
SCHTASKS=${HERMES_HEAL_SCHTASKS:-/mnt/c/Windows/System32/schtasks.exe}
WSL_RUN=${HERMES_HEAL_WSL_RUN:-/run/WSL}
TASK="Hermes Ollama"

answer() { printf '%s\n' "$*"; printf 'hermes-heal: %s\n' "$*" >&2; exit 0; }

word=""
IFS= read -r -t 5 -n 32 word || true
word=${word%$'\r'}
case "$word" in
  relay|redirect|ollama|host) ;;
  *) answer "error unknown request (only relay, redirect, ollama, host)" ;;
esac

mkdir -p "$STATE" 2>/dev/null || true
if command -v flock >/dev/null 2>&1 && exec 9>"$STATE/lock"; then
  flock -w 60 9 || answer "error another fix is still running"
fi
stamp="$STATE/$word.last"
now=$(date +%s)
if [[ -f $stamp ]]; then
  last=$(<"$stamp"); [[ $last =~ ^[0-9]+$ ]] || last=0
  if (( now - last < COOLDOWN )); then
    answer "error already tried $(( (now - last) / 60 )) min ago; waiting $(( COOLDOWN / 60 )) min between tries"
  fi
fi
printf '%s\n' "$now" > "$stamp" 2>/dev/null || true

out() { tr '\r\n' '  ' | cut -c1-150; }

case "$word" in
  redirect)
    if msg=$(systemctl restart hermes-ollama-redirect.service 2>&1); then
      answer "ok restarted hermes-ollama-redirect"
    fi
    answer "error systemctl restart hermes-ollama-redirect failed: $(out <<<"$msg")"
    ;;
  host)
    if msg=$(systemctl restart ollama.service 2>&1); then
      answer "ok restarted ollama.service"
    fi
    answer "error systemctl restart ollama failed: $(out <<<"$msg")"
    ;;
  relay)
    user=$(sed -n 's/^HEAL_USER=\([a-z_][a-z0-9_-]*\)[[:space:]]*$/\1/p' "$CONF" 2>/dev/null | head -n1)
    [[ -n $user ]] || answer "error no HEAL_USER in $CONF (re-run: sudo bash hermes/ci/install-pc-runner.sh --refresh)"
    uid=$(id -u "$user" 2>/dev/null) || answer "error user $user doesn't exist"
    [[ -S /run/user/$uid/bus ]] || answer "error $user's systemd isn't running (sudo loginctl enable-linger $user)"
    if msg=$(runuser -u "$user" -- env XDG_RUNTIME_DIR="/run/user/$uid" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
        systemctl --user restart hermes-ollama-relay.service 2>&1); then
      answer "ok restarted hermes-ollama-relay (user $user)"
    fi
    answer "error restarting $user's hermes-ollama-relay failed: $(out <<<"$msg")"
    ;;
  ollama)
    [[ -x $SCHTASKS ]] || answer "error $SCHTASKS not found (is /mnt/c mounted in WSL?)"
    # systemd services don't get WSL_INTEROP: use the newest interop socket WSL made
    sock=$(ls -t "$WSL_RUN"/*_interop 2>/dev/null | head -n1)
    [[ -n $sock ]] || answer "error no WSL interop socket in $WSL_RUN (Windows programs can't start from WSL)"
    if msg=$(cd "${SCHTASKS%/*}" && WSL_INTEROP="$sock" timeout 30 "$SCHTASKS" /Run /TN "$TASK" 2>&1); then
      answer "ok started the '$TASK' task on Windows"
    fi
    answer "error schtasks /Run '$TASK' failed: $(out <<<"$msg")"
    ;;
esac
