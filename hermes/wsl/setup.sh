#!/usr/bin/env bash
# ==============================================================================
#  hermes/wsl/setup.sh — the Linux half of the Windows install. Runs INSIDE WSL
#  (Debian or Ubuntu, systemd on), started by hermes/wsl/install.ps1. Safe to re-run.
#
#  Builds the same Hermes as on Pop!_OS: Docker Engine in WSL, minikube, kagent,
#  the manifests from git through Argo CD, and user units that start it all at boot.
#  Ollama runs on Windows, not here. Long steps print a heartbeat every 30 s.
#
#  Env (set by install.ps1): LAN_IP  PI_HOST (192.168.1.3)  PI_USER (pi)
#       MINIKUBE_CPUS (6)  MINIKUBE_MEMORY (10g)  KAGENT_VERSION (v1.0.0)
#       HERMES_PROFILE: main (default) or npu. npu = the NPU agent, Hermes's standby on the laptop
#       (hermes/npu-agent/README.md): model from OVMS on Windows (NPU) instead of Ollama, the
#       hermes/npu-agent overlay instead of Argo CD, nothing exposed to the LAN, no SSH key copied
#       to the Pi and no switch to the Pi's database (both done by hand, see that README).
# ==============================================================================
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
PI_HOST=${PI_HOST:-192.168.1.3}
PI_USER=${PI_USER:-pi}
HERMES_PROFILE=${HERMES_PROFILE:-main}
case "$HERMES_PROFILE" in main) NPU=false ;; npu) NPU=true ;; *) echo "HERMES_PROFILE must be main or npu"; exit 1 ;; esac
if $NPU; then LAN_IP=${LAN_IP:-}; else LAN_IP=${LAN_IP:?set LAN_IP to the PC LAN address}; fi
AGENT=hermes; $NPU && AGENT=npu-agent   # the kagent Agent this machine serves
OVMS_PORT=${OVMS_PORT:-8765}
KAGENT_VERSION=${KAGENT_VERSION:-v1.0.0}
HELM_VERSION=${HELM_VERSION:-v3.16.4}
MINIKUBE_CPUS=${MINIKUBE_CPUS:-6}
MINIKUBE_MEMORY=${MINIKUBE_MEMORY:-10g}
BIN="$HOME/.local/bin"; mkdir -p "$BIN"; export PATH="$BIN:$PATH"
KEY="$HOME/.ssh/hermes_pi_ed25519"
ARGO_KEY="$HOME/.ssh/argocd_homelab-as-code_ed25519"
say() { echo -e "\033[1;36m▸\033[0m $*"; }
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*"; exit 1; }
# These values end up in sed expressions and systemd units: addresses must be plain IPv4, ports digits.
IPV4='^([0-9]{1,3}\.){3}[0-9]{1,3}$'
[[ "$PI_HOST" =~ $IPV4 ]] || die "PI_HOST must be an IPv4 address (got '$PI_HOST')"
[[ -z "$LAN_IP" || "$LAN_IP" =~ $IPV4 ]] || die "LAN_IP must be an IPv4 address (got '$LAN_IP')"
for v in OVMS_PORT WSL_A2A_PORT WSL_STATUS_PORT; do
  [[ -z "${!v:-}" || "${!v}" =~ ^[0-9]{1,5}$ ]] || die "$v must be a port number (got '${!v}')"
done
# hb <label> <command...>: run a long step and print a line every 30 s, so a quiet step
# (downloads, minikube, rollouts) doesn't look stuck. Returns the command's exit code.
hb() {
  local label=$1; shift
  local t0 beat rc=0; t0=$(date +%s)
  ( while sleep 30; do echo "   … $label: still working ($(( $(date +%s) - t0 )) s)"; done ) &
  beat=$!
  "$@" || rc=$?
  kill "$beat" 2>/dev/null; wait "$beat" 2>/dev/null || true
  return "$rc"
}
[[ $EUID -ne 0 ]] || die "run as your WSL user, not root"
grep -qi microsoft /proc/version || echo "⚠ not WSL: this is the Windows installer's half (Pop!_OS: hermes/README.md)"
[[ -d /run/systemd/system ]] || die "systemd is off in WSL: install.ps1 turns it on (then wsl --shutdown)"

# Debian's WSL image is minimal: the basics first
need=(); for c in curl:curl ip:iproute2 ssh:openssh-client python3:python3 sg:login git:git socat:socat; do
  command -v "${c%%:*}" >/dev/null || need+=("${c#*:}"); done
if (( ${#need[@]} )); then
  say "0) basic packages: ${need[*]}"
  hb "apt" bash -c "sudo apt-get update -qq && sudo apt-get install -y -qq ca-certificates ${need[*]} >/dev/null"
fi

fetch() {  # fetch <url> <dest> <sha256-url>: download and check the published checksum
  local t; t=$(mktemp); curl -fsSL "$1" -o "$t"
  echo "$(curl -fsSL "$3" | awk '{print $1}')  $t" | sha256sum -c --quiet - || { rm -f "$t"; die "checksum mismatch: $1"; }
  install -m 755 "$t" "$2"; rm -f "$t"
}

# ------------------------------------------------------------------ 1) Docker Engine in WSL
# Mirrored networking (used before; now NAT, see install.ps1) showed Windows's routes in WSL. A full-tunnel VPN on Windows (0.0.0.0/1 +
# 128.0.0.0/1) makes Docker think every address pool is taken and dockerd won't start
# ("all predefined address pools have been fully subnetted"), so give it fixed ranges first.
if [[ ! -f /etc/docker/daemon.json ]]; then
  sudo mkdir -p /etc/docker
  printf '%s\n' '{' '  "bip": "172.30.0.1/16",' \
    '  "default-address-pools": [{ "base": "172.31.0.0/16", "size": 24 }]' '}' \
    | sudo tee /etc/docker/daemon.json >/dev/null
fi
# The same VPN has a smaller MTU (1380) than Docker's bridges (1500): from containers ping works
# but TLS handshakes time out, so minikube can't pull images. Clamp TCP MSS on forwarded traffic.
sudo tee /etc/systemd/system/hermes-mss-clamp.service >/dev/null <<'EOF'
[Unit]
Description=Clamp TCP MSS for containers (VPN on Windows has a smaller MTU than Docker's bridges)
After=docker.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'iptables -t mangle -C FORWARD -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null || iptables -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu'
[Install]
WantedBy=multi-user.target
EOF
if ! command -v docker >/dev/null; then
  say "1) Docker Engine (inside WSL, no Docker Desktop needed)"
  hb "Docker install" bash -c "curl -fsSL https://get.docker.com | sudo sh"
fi
hb "starting Docker" sudo systemctl enable --now docker >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now hermes-mss-clamp >/dev/null 2>&1
id -nG | grep -qw docker || sudo usermod -aG docker "$USER"
if ! docker info >/dev/null 2>&1; then
  say "   (continuing with the docker group)"
  exec sg docker -c "$(printf '%q ' bash "$0" "$@")"
fi
# The systemd user manager keeps the groups it started with. Started before "docker" was added,
# its units (minikube, the Ollama relay) can't reach Docker: minikube.service then waits in
# "until docker info" for 15 min, and every unit that wants it hangs too. Restart it once.
DOCKER_GID=$(getent group docker | cut -d: -f3)
UM=$(pgrep -u "$USER" -x systemd | head -1 || true)
if [[ -n "$UM" ]] && ! grep -qE "^Groups:.*\b$DOCKER_GID\b" "/proc/$UM/status"; then
  say "   restarting your systemd user manager, so its units get the docker group"
  sudo systemctl restart "user@$(id -u).service"
  sleep 2
fi

# ------------------------------------------------------------------ 2) CLIs
say "2) kubectl, minikube, helm, kagent → $BIN"
command -v kubectl >/dev/null || { v=$(curl -fsSL https://dl.k8s.io/release/stable.txt)
  fetch "https://dl.k8s.io/release/$v/bin/linux/amd64/kubectl" "$BIN/kubectl" \
        "https://dl.k8s.io/release/$v/bin/linux/amd64/kubectl.sha256"; }
command -v minikube >/dev/null || fetch \
  https://storage.googleapis.com/minikube/releases/latest/minikube-linux-amd64 "$BIN/minikube" \
  https://storage.googleapis.com/minikube/releases/latest/minikube-linux-amd64.sha256
if ! command -v helm >/dev/null; then
  t=$(mktemp -d); curl -fsSL "https://get.helm.sh/helm-$HELM_VERSION-linux-amd64.tar.gz" -o "$t/h.tgz"
  echo "$(curl -fsSL "https://get.helm.sh/helm-$HELM_VERSION-linux-amd64.tar.gz.sha256sum" | awk '{print $1}')  $t/h.tgz" \
    | sha256sum -c --quiet - || die "helm checksum mismatch"
  tar -xzf "$t/h.tgz" -C "$t" && install -m 755 "$t/linux-amd64/helm" "$BIN/helm"; rm -rf "$t"
fi
command -v kagent >/dev/null || fetch \
  "https://github.com/kagent-dev/kagent/releases/download/$KAGENT_VERSION/kagent-linux-amd64" "$BIN/kagent" \
  "https://github.com/kagent-dev/kagent/releases/download/$KAGENT_VERSION/kagent-linux-amd64.sha256"

# ------------------------------------------------------------------ 3) cluster
say "3) minikube ($MINIKUBE_CPUS CPUs, $MINIKUBE_MEMORY)"
# Persist the host-aware limits for the next minikube start too. Existing running clusters keep
# their current allocation until restarted; this installer does not interrupt an active cluster.
minikube config set cpus "$MINIKUBE_CPUS" >/dev/null
minikube config set memory "$MINIKUBE_MEMORY" >/dev/null
minikube status >/dev/null 2>&1 || hb "minikube" minikube start --driver=docker --kubernetes-version=v1.37.0 \
  --cpus="$MINIKUBE_CPUS" --memory="$MINIKUBE_MEMORY" --disk-size=40g
# After WSL restarts, Docker brings the minikube container back on a new API port, so kubectl
# would still point at the old one ("kubectl is pointing to stale minikube-vm", issue #112)
minikube update-context >/dev/null 2>&1 || true

# CoreDNS forwards to the node's resolver, which ends in WSL's DNS tunnel. That tunnel never
# answers SRV queries, and gRPC asks for _grpclb SRV records: kagent-controller then times out
# dialing substrate ("dial ate-api ... context deadline exceeded") and crash-loops. Forward to the
# Pi's Pi-hole instead, with the LAN router as fallback.
LAN_GW=$(ip route | awk '/^default/ && /eth|en/ {print $3; exit}')
[[ -z "$LAN_GW" || "$LAN_GW" =~ $IPV4 ]] || LAN_GW=""
UPSTREAM="$PI_HOST${LAN_GW:+ $LAN_GW}"
if ! kubectl -n kube-system get configmap coredns -o jsonpath='{.data.Corefile}' | grep -q "forward \. $UPSTREAM "; then
  say "   cluster DNS → Pi-hole ($UPSTREAM)"
  kubectl -n kube-system get configmap coredns -o jsonpath='{.data.Corefile}' \
    | sed -E "s#forward \. [^{]+\{#forward . $UPSTREAM {\n           policy sequential#" > /tmp/Corefile
  kubectl -n kube-system create configmap coredns --from-file=Corefile=/tmp/Corefile \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null 2>&1
  kubectl -n kube-system rollout restart deploy/coredns >/dev/null
  hb "cluster DNS" kubectl -n kube-system rollout status deploy/coredns --timeout=120s >/dev/null
fi

if $NPU; then
# The NPU agent's model: OVMS on Windows listens only on Windows's WSL adapter (hermes/npu-agent/ovms/
# start-ovms.ps1), which is WSL's default gateway. Relay minikube's bridge :$OVMS_PORT to it
# (hermes/npu-agent/00-ovms-bridge.yaml). The gateway is read when the relay starts, so it follows
# a new WSL address after a restart.
BRIDGE_IP=$(docker network inspect minikube -f '{{range .IPAM.Config}}{{.Gateway}}{{end}}')
[[ "$BRIDGE_IP" == 192.168.49.1 ]] || die "minikube's bridge is $BRIDGE_IP, but hermes/npu-agent/00-ovms-bridge.yaml expects 192.168.49.1"
say "   relaying OVMS (Windows, NPU) to the minikube bridge $BRIDGE_IP:$OVMS_PORT"
U="$HOME/.config/systemd/user"; mkdir -p "$U"
cat > "$BIN/npu-ovms-relay" <<EOF
#!/bin/sh
# minikube's $BRIDGE_IP:$OVMS_PORT -> OVMS on Windows (WSL's default gateway, read at each start)
gw=\$(ip route | awk '/^default/ {print \$3; exit}')
[ -n "\$gw" ] || { echo "no default route in WSL" >&2; exit 1; }
exec /usr/bin/socat TCP-LISTEN:$OVMS_PORT,bind=$BRIDGE_IP,fork,reuseaddr "TCP:\$gw:$OVMS_PORT"
EOF
chmod 755 "$BIN/npu-ovms-relay"
cat > "$U/npu-ovms-relay.service" <<EOF
[Unit]
Description=OVMS on Windows (WSL gateway:$OVMS_PORT) for minikube at $BRIDGE_IP:$OVMS_PORT (NPU agent)
After=minikube.service
Wants=minikube.service
[Service]
ExecStart=%h/.local/bin/npu-ovms-relay
Restart=always
RestartSec=5
[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable npu-ovms-relay >/dev/null 2>&1
systemctl --user restart npu-ovms-relay
WIN_GW=$(ip route | awk '/^default/ {print $3; exit}')
if curl -s -m 5 "http://$WIN_GW:$OVMS_PORT/v2/models/phi4/ready" -o /dev/null -w '%{http_code}' | grep -q 200; then
  ok "OVMS: minikube → $BRIDGE_IP:$OVMS_PORT → Windows $WIN_GW:$OVMS_PORT (phi4 ready)"
else
  echo -e "\033[0;33m⚠\033[0m OVMS doesn't answer on Windows $WIN_GW:$OVMS_PORT yet (task 'NPU agent OVMS' and the firewall rule from install.ps1 -NpuAgent; the first NPU compile takes ~2 min). Continuing."
fi
else
# Ollama runs on Windows. git (00-ollama-bridge.yaml) says the cluster finds Ollama at
# host.minikube.internal:11434, the minikube bridge, as on Pop!_OS. So WSL listens there and relays to
# Ollama on Windows (hermes/wsl/ollama-relay.sh), instead of patching the manifest (Argo would revert it).
say "   relaying Ollama (on Windows) to the minikube bridge"
install -m 755 "$REPO/hermes/wsl/ollama-relay.sh" "$BIN/hermes-ollama-relay"
WIN_OLLAMA=$(LAN_IP="$LAN_IP" "$BIN/hermes-ollama-relay" --check) \
  || die "WSL can't reach Ollama on Windows (OLLAMA_HOST=0.0.0.0:11434 and the 'Hermes Ollama' firewall rule; install.ps1 sets both)"
OLLAMA_IP=$(docker network inspect minikube -f '{{range .IPAM.Config}}{{.Gateway}}{{end}}')
[[ "$OLLAMA_IP" =~ $IPV4 ]] || die "minikube's bridge gateway isn't an IPv4 address: '$OLLAMA_IP'"
# minikube puts host.minikube.internal in CoreDNS on every start; 00-ollama-bridge.yaml needs it there.
bash "$REPO/hermes/host-dns.sh" "$OLLAMA_IP"
# The relay listens on 11435 and a nat rule turns the cluster's 11434 into 11435 (a system unit:
# it needs root). That dates from mirrored networking, where Windows's Ollama held 11434 in WSL too.
RELAY_PORT=11435
sudo tee /etc/systemd/system/hermes-ollama-redirect.service >/dev/null <<EOF
[Unit]
Description=minikube's $OLLAMA_IP:11434 → the Ollama relay on :$RELAY_PORT (port 11434 is Windows's)
After=docker.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'iptables -t nat -C PREROUTING -d $OLLAMA_IP/32 -p tcp --dport 11434 -j REDIRECT --to-ports $RELAY_PORT 2>/dev/null || iptables -t nat -I PREROUTING -d $OLLAMA_IP/32 -p tcp --dport 11434 -j REDIRECT --to-ports $RELAY_PORT'
ExecStop=-/usr/sbin/iptables -t nat -D PREROUTING -d $OLLAMA_IP/32 -p tcp --dport 11434 -j REDIRECT --to-ports $RELAY_PORT
[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable hermes-ollama-redirect >/dev/null 2>&1
sudo systemctl restart hermes-ollama-redirect
# Windows's address is NOT written here: the relay picks it at each start (WSL's gateway changes on
# every WSL restart; a fixed one went stale and took Hermes down).
U="$HOME/.config/systemd/user"; mkdir -p "$U"
cat > "$U/hermes-ollama-relay.service" <<EOF
[Unit]
Description=Ollama on Windows for minikube at $OLLAMA_IP:11434 (relay on :$RELAY_PORT; hermes/wsl/ollama-relay.sh)
After=minikube.service
Wants=minikube.service
StartLimitIntervalSec=0
[Service]
Environment=OLLAMA_BIND=$OLLAMA_IP RELAY_PORT=$RELAY_PORT LAN_IP=$LAN_IP
ExecStart=%h/.local/bin/hermes-ollama-relay
Restart=always
RestartSec=5
[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable hermes-ollama-relay >/dev/null 2>&1
systemctl --user restart hermes-ollama-relay
ok_ollama=""
for _ in 1 2 3 4 5; do
  minikube ssh -- curl -s -m 4 "http://$OLLAMA_IP:11434/api/version" 2>/dev/null | grep -q version && { ok_ollama=1; break; }
  sleep 2
done
[[ -n "$ok_ollama" ]] || die "minikube can't reach the Ollama relay at $OLLAMA_IP:11434 (systemctl --user status hermes-ollama-relay)"
ok "Ollama: minikube → $OLLAMA_IP:11434 → Windows $WIN_OLLAMA:11434 (picked again at each relay start)"
fi

# ------------------------------------------------------------------ 4) kagent
# Installed with its own (bundled) database; step 5b moves its memory to the Pi.
kubectl create namespace kagent --dry-run=client -o yaml | kubectl apply -f - >/dev/null
# kagent 1.0's CLI can leave its helm release "pending-install" (its --wait times out during the
# first golden build): check the controller instead; use-shared-db.sh --fix-pending repairs the record
if ! kubectl -n kagent get deployment kagent-controller >/dev/null 2>&1; then
  say "4) kagent (kagent-config.yaml)"
  (cd "$REPO/hermes/kagent" && OLLAMA_API_KEY=ollama hb "kagent install" kagent --config kagent-config.yaml install --namespace kagent)
fi
hb "kagent controller" kubectl rollout status deployment/kagent-controller -n kagent --timeout=600s

# ------------------------------------------------------------------ 5) secrets (not in git)
say "5) SSH key for the Pi ($PI_USER@$PI_HOST)"
mkdir -p ~/.ssh && chmod 700 ~/.ssh
[[ -f "$KEY" ]] || ssh-keygen -q -t ed25519 -N '' -C "hermes-agent@$(hostname)-wsl" -f "$KEY"
if $NPU; then
  # Adding a key to the Pi changes the Pi, so the NPU agent never does it by itself, and it doesn't even
  # try the key before it's added: each rejected key counts as a failed login for the Pi's fail2ban.
  # The key is added by hand (hermes/npu-agent/README.md → "SSH key"), which leaves the .added marker.
  if [[ -f "$KEY.added" ]]; then
    ok "Pi key marked as added ($KEY.added)"
  else
    echo -e "\033[0;33m⚠\033[0m Hermes's tools can't reach the Pi until this key is on it (only after the owner says yes):"
    echo "   $(cat "$KEY.pub")"
  fi
else
  ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new "$PI_USER@$PI_HOST" true 2>/dev/null \
    || { echo "   type the Pi's password once:"; ssh-copy-id -i "$KEY.pub" "$PI_USER@$PI_HOST"; }
fi
kubectl create namespace hermes-tools --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl -n hermes-tools create secret generic hermes-ssh-key --from-file=id_ed25519="$KEY" \
  --from-file=known_hosts="$REPO/hermes/ssh-mcp/known_hosts" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
if $NPU; then
  # kagent's OpenAI provider wants a key Secret; OVMS checks none. A placeholder, not a secret.
  kubectl -n kagent create secret generic ovms-api-key --from-literal=OPENAI_API_KEY=ovms-needs-no-key \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
elif ! kubectl -n kagent get secret github-mcp >/dev/null 2>&1; then
  read -rsp "GitHub token for Hermes (same one as on Pop!_OS; Enter = skip): " T; echo
  # Skipped: a placeholder, because the Agent won't start while its RemoteMCPServer "github"
  # points at a missing secret. The GitHub tools just fail until a real token replaces it.
  for ns in kagent hermes-tools; do
    kubectl -n "$ns" create secret generic github-mcp --from-literal=authorization="Bearer ${T:-none}" \
      --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  done
  unset T
fi

# ------------------------------------------------------------------ 5b) memory on the Pi
# Same memory as Pop!_OS: kagent-db on the Pi (hermes/kagent/use-shared-db.sh). Not fatal:
# without it this OS keeps its own memory. SHARED_MEMORY=no skips it.
if $NPU; then
  # One writer to the Pi's database: the NPU agent switches by hand, after checking that the main Hermes
  # isn't connected, and its controller ends at 0 replicas (hermes/npu-agent/README.md → "Shared memory").
  echo "   (npu: memory stays on this laptop for now; the switch to the Pi is a manual step)"
elif [[ "${SHARED_MEMORY:-yes}" == yes ]]; then
  if ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=5 "$PI_USER@$PI_HOST" "docker inspect kagent-db" >/dev/null 2>&1; then
    say "5b) Hermes's memory on the Pi (kagent-db)"
    PI_HOST=$PI_HOST PI_USER=$PI_USER KEY=$KEY bash "$REPO/hermes/kagent/use-shared-db.sh" --fix-pending \
      || echo -e "\033[0;33m⚠\033[0m memory stays on this PC for now; fix the line above, then: bash hermes/kagent/use-shared-db.sh"
  else
    echo "   (kagent-db isn't running on the Pi: memory stays on this PC. Later: bash hermes/kagent/use-shared-db.sh)"
  fi
fi

# ------------------------------------------------------------------ 6) manifests: git is the source
if $NPU; then
say "6) NPU agent manifests (hermes/npu-agent overlay; no Argo CD)"
kubectl kustomize --load-restrictor LoadRestrictionsNone "$REPO/hermes/npu-agent" | kubectl apply -f - >/dev/null
hb "Hermes SSH tools" kubectl -n hermes-tools rollout status deploy/hermes-ssh --timeout=300s
else
say "6) Hermes manifests"
kubectl apply -f "$REPO/hermes/manifests/00-ollama-bridge.yaml" >/dev/null
# 04 reads the prompt from the ConfigMap hermes-prompt (systemPromptFrom). Applying it over a template
# that still has the old inline prompt fails ("at most one of systemPrompt, systemPromptFrom"): drop it.
if kubectl -n kagent get agenttemplate hermes-it -o jsonpath='{.spec.systemPrompt}' 2>/dev/null | grep -q .; then
  kubectl -n kagent patch agenttemplate hermes-it --type=json -p '[{"op":"remove","path":"/spec/systemPrompt"}]' >/dev/null
fi
for f in 01-modelconfig 02-ssh-mcp 03-harness 06-playwright-mcp 07-github-mcp 04-agenttemplate 05-agent; do
  kubectl apply -f "$REPO/hermes/manifests/$f.yaml" >/dev/null
done
hb "Hermes SSH tools" kubectl -n hermes-tools rollout status deploy/hermes-ssh --timeout=300s
# Argo CD keeps it equal to main from now on, like on Pop!_OS.
if ! kubectl get namespace argocd >/dev/null 2>&1; then
  say "   Argo CD"
  kubectl create namespace argocd >/dev/null
  hb "Argo CD install" kubectl apply -n argocd --server-side -f https://raw.githubusercontent.com/argoproj/argo-cd/v3.6.3/manifests/install.yaml >/dev/null
fi
[[ -f "$ARGO_KEY" ]] || ssh-keygen -q -t ed25519 -N '' -C "argocd-hermes@$(hostname)-wsl (read-only deploy key)" -f "$ARGO_KEY"
kubectl -n argocd create secret generic repo-homelab-as-code --from-literal=type=git \
  --from-literal=url=git@github.com:your-github-user/homelab-as-code.git --from-file=sshPrivateKey="$ARGO_KEY" \
  --dry-run=client -o yaml | kubectl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml \
  | kubectl apply -f - >/dev/null
hb "Argo CD" kubectl -n argocd rollout status deploy/argocd-repo-server --timeout=300s >/dev/null
kubectl apply -f "$REPO/hermes/argocd/hermes-app.yaml" >/dev/null
fi

# ------------------------------------------------------------------ 7) start at boot
# The LAN can't reach WSL's NAT address, so the A2A
# port-forward listens on WSL_A2A_PORT and Windows relays $LAN_IP:8083 to it (install.ps1 step 4b).
WSL_A2A_PORT="${WSL_A2A_PORT:-18083}"
# hermes-status (minikube / pods / Argo CD state for the bot's /hermes status): Windows relays 8084 to it
WSL_STATUS_PORT="${WSL_STATUS_PORT:-18084}"
# npu: A2A only on WSL's localhost (for tests from this laptop), no status endpoint and no Windows
# relay, so the Pi's bot can't reach it (no double Telegram replies; failover is a later change).
A2A_BIND=0.0.0.0; UNITS=(minikube hermes-a2a hermes-ui hermes-status)
$NPU && { A2A_BIND=127.0.0.1; UNITS=(minikube hermes-a2a hermes-ui npu-ovms-relay); }
if $NPU; then
  say "7) start at boot (user units; A2A on 127.0.0.1:$WSL_A2A_PORT inside WSL only, nothing on the LAN)"
else
  say "7) start at boot (user units; A2A on :$WSL_A2A_PORT, status on :$WSL_STATUS_PORT; Windows relays $LAN_IP:8083/8084)"
fi
U="$HOME/.config/systemd/user"; mkdir -p "$U/hermes-a2a.service.d" "$HOME/.local/bin"
install -m 755 "$REPO/hermes/status/hermes-status.py" "$HOME/.local/bin/hermes-status.py"
for f in "$REPO"/hermes/systemd/*.service; do
  $NPU && [[ "$(basename "$f")" == hermes-status.service ]] && continue
  sed -e "s/--address 10\.100\.102\.2/--address $A2A_BIND/" \
      -e "s/ 8083:8083/ $WSL_A2A_PORT:8083/" \
      -e "s/--port 8084/--port $WSL_STATUS_PORT/" "$f" > "$U/$(basename "$f")"
done
cp "$REPO/hermes/systemd/hermes-a2a.service.d/after-minikube.conf" "$U/hermes-a2a.service.d/"
# minikube tells WSL from plain Linux by WSL_DISTRO_NAME, which systemd's user manager doesn't have.
# Without it minikube.service (and update-context in hermes-a2a) wrote the node's 192.168.49.2:8443
# while a shell wants 127.0.0.1:<port>, so `minikube status` said "kubeconfig: Misconfigured".
mkdir -p "$HOME/.config/environment.d"
printf 'WSL_DISTRO_NAME=%s\n' "${WSL_DISTRO_NAME:-Debian}" > "$HOME/.config/environment.d/50-wsl.conf"
systemctl --user set-environment "WSL_DISTRO_NAME=${WSL_DISTRO_NAME:-Debian}"   # now; the file covers boots
systemctl --user daemon-reload
hb "start-at-boot units" systemctl --user enable --now "${UNITS[@]}"
if $NPU; then systemctl --user restart hermes-a2a; else
systemctl --user restart hermes-a2a hermes-status; fi   # picks up a changed port or script on a re-run
sudo loginctl enable-linger "$USER"

# ------------------------------------------------------------------ 8) is Hermes up?
# The agent's first start builds a snapshot ("golden build"); its Ready condition says how
# that's going. Not fatal: everything else is installed, and the line printed says what's wrong.
say "8) waiting for the Hermes agent (up to 10 min, a status line every 30 s)"
ready=""; t0=$(date +%s)
while (( $(date +%s) - t0 < 600 )); do
  st=$(kubectl -n kagent get agent "$AGENT" \
        -o jsonpath='{range .status.conditions[?(@.type=="Ready")]}{.status}|{.reason}: {.message}{end}' 2>/dev/null || true)
  [[ "${st%%|*}" == True ]] && { ready=1; break; }
  echo "   … $(( $(date +%s) - t0 )) s: ${st#*|}" | cut -c1-170
  sleep 30
done
a2a=$(systemctl --user is-active hermes-a2a 2>/dev/null || true)
argo=$(kubectl -n argocd get application hermes -o jsonpath='{.status.sync.status}' 2>/dev/null || true)

echo
if $NPU; then
  if [[ -n "$ready" ]]; then
    ok "NPU agent is Ready in WSL (its own memory for now). kagent UI: http://localhost:8082 · A2A: 127.0.0.1:$WSL_A2A_PORT ($a2a), not on the LAN"
  else
    echo -e "\033[0;33m⚠\033[0m Everything is installed, but the NPU agent agent isn't Ready: ${st#*|}" | cut -c1-300
  fi
  echo "   Next, by hand: the Pi SSH key, then the shared memory (hermes/npu-agent/README.md)."
  exit 0
fi
if [[ -n "$ready" ]]; then
  ok "Hermes is Ready in WSL. kagent UI: http://localhost:8082 · A2A for the bot: http://$LAN_IP:8083 ($a2a)"
else
  echo -e "\033[0;33m⚠\033[0m Everything is installed, but the Hermes agent isn't Ready:"
  echo "   ${st#*|}" | cut -c1-300
  echo "   Check again later: kubectl -n kagent get agent hermes"
fi
echo "   Argo CD sync: ${argo:-unknown}$([[ "$argo" == Synced ]] || echo ' (needs the deploy key below on GitHub)')"
echo
echo "Add this read-only deploy key on GitHub (homelab-as-code → Settings → Deploy keys, write access OFF),"
echo "title 'argocd-hermes-windows', so Argo CD keeps Windows equal to main:"
cat "$ARGO_KEY.pub"
