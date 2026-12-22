#!/bin/sh
# ==============================================================================
#  hermes/wsl/ollama-relay.sh — runs as the user unit hermes-ollama-relay inside WSL (NAT networking).
#  setup.sh installs it as ~/.local/bin/hermes-ollama-relay.
#
#  The cluster reaches Ollama at the minikube bridge (host.minikube.internal = OLLAMA_BIND, usually
#  192.168.49.1) on 11434; the system unit hermes-ollama-redirect turns that into RELAY_PORT, where
#  this relay listens and forwards to Ollama on Windows.
#
#  Windows's address is picked each time the relay starts, never written into the unit: WSL's
#  default gateway (Windows on WSL's NAT switch, e.g. 172.26.192.1) is new after every WSL restart,
#  and a fixed address went stale and broke Hermes. A WSL restart restarts this unit, so it follows.
#  Order: the gateway, then the PC's LAN address (LAN_IP). Until one answers, nothing listens and
#  systemd starts it again (Ollama on Windows may still be starting).
#
#  Env: OLLAMA_BIND (192.168.49.1)  RELAY_PORT (11435)  LAN_IP (optional)
#  Check: hermes-ollama-relay --check   (prints the address it would use; listens on nothing)
# ==============================================================================
set -u
BIND=${OLLAMA_BIND:-192.168.49.1}
PORT=${RELAY_PORT:-11435}
LAN=${LAN_IP:-}

pick() {
  gw=$(ip route 2>/dev/null | awk '/^default/ {print $3; exit}')
  for ip in $gw $LAN; do
    if curl -s -m 3 "http://$ip:11434/api/version" 2>/dev/null | grep -q version; then
      echo "$ip"; return 0
    fi
  done
  echo "Ollama on Windows doesn't answer on :11434 at the WSL gateway (${gw:-none}) or LAN_IP (${LAN:-unset})" >&2
  return 1
}

if [ "${1:-}" = "--check" ]; then
  pick
  exit
fi

if target=$(pick); then
  echo "relaying $BIND:$PORT -> Ollama on Windows at $target:11434"
  exec socat "TCP-LISTEN:$PORT,bind=$BIND,fork,reuseaddr" "TCP:$target:11434,connect-timeout=5"
fi
sleep 10   # systemd (Restart=always) tries again
exit 1
