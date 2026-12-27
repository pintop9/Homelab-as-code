#!/usr/bin/env bash
# ==============================================================================
#  hermes/install.sh — set up (or update) Hermes on a Linux PC, all steps of
#  hermes/README.md. Safe to re-run: every step skips what's already done.
#  Called by ../install.sh for the "ai-agent" role. Windows: hermes/wsl/install.ps1 (WSL 2).
#  Debian/Ubuntu/Pop!_OS (apt) and Arch/Omarchy (pacman). Same result as hermes/wsl/setup.sh:
#  tools, models, minikube + kagent, cluster DNS → Pi-hole, the tool servers (SSH, Playwright,
#  GitHub), memory on the Pi (kagent-db), Argo CD following main, start at boot.
#  The cluster part (steps 3–5) can also be done with Terraform: hermes/terraform.
#
#    bash hermes/install.sh                    steps 2–6 (tools already installed)
#    bash hermes/install.sh --install-tools    also step 1: Docker, Ollama, minikube,
#                                              kubectl, helm, kagent CLI (asks sudo)
#    bash hermes/install.sh --firewall         also the ufw rules (asks sudo)
#    bash hermes/install.sh --no-cluster       start minikube, but leave kagent + the manifests
#                                              to Terraform (hermes/terraform)
#
#  Env: PI_HOST (192.168.1.3)  PI_USER (pi)  LAN_IP (this PC, detected)
#       KAGENT_VERSION (v1.0.0)  HELM_VERSION (v3.16.4)
#       MINIKUBE_CPUS (8)  MINIKUBE_MEMORY (12g)
# ==============================================================================
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
REPO=$(pwd)
PI_HOST=${PI_HOST:-192.168.1.3}
PI_USER=${PI_USER:-pi}
LAN_IP=${LAN_IP:-$(ip -4 route get "$PI_HOST" 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' || true)}
KAGENT_VERSION=${KAGENT_VERSION:-v1.0.0}
HELM_VERSION=${HELM_VERSION:-v3.16.4}
MINIKUBE_CPUS=${MINIKUBE_CPUS:-8}
MINIKUBE_MEMORY=${MINIKUBE_MEMORY:-12g}
KEY="$HOME/.ssh/hermes_pi_ed25519"
ARGO_KEY="$HOME/.ssh/argocd_homelab-as-code_ed25519"
BIN="$HOME/.local/bin"
INSTALL_TOOLS=false FIREWALL=false CLUSTER=true
for a in "$@"; do
  case "$a" in
    --install-tools) INSTALL_TOOLS=true ;;
    --firewall) FIREWALL=true ;;
    --no-cluster) CLUSTER=false ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done
say() { echo -e "\033[1;36m▸\033[0m $*"; }
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*"; exit 1; }

[[ $EUID -ne 0 ]] || die "Run as your normal user (it asks for sudo where needed)."
[[ -n "$LAN_IP" ]] || die "Can't tell this PC's LAN address: set LAN_IP=192.168.1.x"
mkdir -p "$BIN"; export PATH="$BIN:$PATH"
case "$(uname -m)" in x86_64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; *) die "unsupported CPU $(uname -m)" ;; esac

fetch_verified() {   # fetch_verified <url> <dest> [sha256-url]: download, check the published checksum
  local tmp; tmp=$(mktemp)
  curl -fsSL "$1" -o "$tmp"
  if [[ -n "${3:-}" ]]; then
    local want; want=$(curl -fsSL "$3" | awk '{print $1}')
    echo "$want  $tmp" | sha256sum -c --quiet - || { rm -f "$tmp"; die "checksum mismatch for $1"; }
  fi
  install -m 755 "$tmp" "$2"; rm -f "$tmp"
}

# ------------------------------------------------------------------ 1) tools
if $INSTALL_TOOLS; then
  say "1) tools → $BIN"
  if ! command -v docker >/dev/null; then
    if command -v pacman >/dev/null; then   # Arch / Omarchy (Omarchy ships Docker; this is for a trimmed install)
      sudo pacman -S --needed --noconfirm docker docker-buildx
      sudo systemctl enable --now docker.socket
    else                                    # get.docker.com only knows apt/dnf/zypper
      curl -fsSL https://get.docker.com | sudo sh
    fi
  fi
  # Omarchy leaves you out of the docker group on purpose (it equals root); minikube's docker driver
  # needs it. Same as Omarchy's Setup > Security > Sudoless Docker.
  if ! id -nG "$USER" | tr ' ' '\n' | grep -qx docker; then
    sudo usermod -aG docker "$USER"
    die "Added you to the docker group (minikube needs it). Log out and back in, then run this again."
  fi
  if ! command -v kubectl >/dev/null; then
    v=$(curl -fsSL https://dl.k8s.io/release/stable.txt)
    fetch_verified "https://dl.k8s.io/release/$v/bin/linux/$ARCH/kubectl" "$BIN/kubectl" \
      "https://dl.k8s.io/release/$v/bin/linux/$ARCH/kubectl.sha256"
  fi
  command -v minikube >/dev/null || fetch_verified \
    "https://storage.googleapis.com/minikube/releases/latest/minikube-linux-$ARCH" "$BIN/minikube" \
    "https://storage.googleapis.com/minikube/releases/latest/minikube-linux-$ARCH.sha256"
  if ! command -v helm >/dev/null; then
    t=$(mktemp -d)
    curl -fsSL "https://get.helm.sh/helm-$HELM_VERSION-linux-$ARCH.tar.gz" -o "$t/helm.tgz"
    want=$(curl -fsSL "https://get.helm.sh/helm-$HELM_VERSION-linux-$ARCH.tar.gz.sha256sum" | awk '{print $1}')
    echo "$want  $t/helm.tgz" | sha256sum -c --quiet - || die "helm checksum mismatch"
    tar -xzf "$t/helm.tgz" -C "$t" && install -m 755 "$t/linux-$ARCH/helm" "$BIN/helm"; rm -rf "$t"
  fi
  command -v kagent >/dev/null || fetch_verified \
    "https://github.com/kagent-dev/kagent/releases/download/$KAGENT_VERSION/kagent-linux-$ARCH" "$BIN/kagent" \
    "https://github.com/kagent-dev/kagent/releases/download/$KAGENT_VERSION/kagent-linux-$ARCH.sha256"
  if ! command -v ollama >/dev/null; then
    if command -v pacman >/dev/null; then   # Arch's own packages: ollama-cuda for an NVIDIA GPU
      pkg=ollama; nvidia-smi >/dev/null 2>&1 && pkg=ollama-cuda
      sudo pacman -S --needed --noconfirm "$pkg"
      sudo systemctl enable ollama
    else
      curl -fsSL https://ollama.com/install.sh | sh
    fi
  fi
  # Each setting Hermes needs gets its own drop-in, hermes-<name>.conf, which only this installer writes.
  # No other file in ollama.service.d is read or changed, so a manual override there is left alone.
  d=/etc/systemd/system/ollama.service.d changed=false
  hermes_env() {       # hermes_env NAME VALUE: write hermes-NAME.conf only when its content differs
    local file="$d/hermes-$1.conf" want
    want=$(printf '[Service]\nEnvironment=%s=%s\n' "$1" "$2")
    if [[ "$(sudo cat "$file" 2>/dev/null)" != "$want" ]]; then
      sudo mkdir -p "$d"
      printf '%s\n' "$want" | sudo tee "$file" >/dev/null
      changed=true
    fi
  }
  if [[ -d /etc/systemd/system ]]; then
    hermes_env OLLAMA_HOST 0.0.0.0:11434
    hermes_env OLLAMA_FLASH_ATTENTION 1
    hermes_env OLLAMA_KV_CACHE_TYPE q8_0
    hermes_env OLLAMA_KEEP_ALIVE 24h     # keep the model loaded between chats (default 5m)
  fi
  if $changed; then
    sudo systemctl daemon-reload && sudo systemctl restart ollama
  fi
  ok "tools installed"
fi

for t in docker minikube kubectl kagent ollama; do
  command -v "$t" >/dev/null || die "missing: $t (run with --install-tools, or hermes/README.md step 1)"
done
docker info >/dev/null 2>&1 || die "Docker isn't running, or you're not in the docker group (bash hermes/install.sh --install-tools adds you; then log out/in)."

say "2) model"
# The agents' models (manifests/01-modelconfig.yaml): Hermes's, and the Coder's (Agent coder; the bot's
# /hermes status switches between them). hermes3-it is kept only as the rollback. nomic-embed-text:
# the embeddings for Hermes's long-term memory (kagent-db on the Pi, step 5b).
for m in qwen3:8b qwen3.5:9b nomic-embed-text; do
  # ollama list shows an untagged model as name:latest
  ollama list | awk 'NR>1 {sub(/:latest$/, "", $1); print $1}' | grep -qxF "${m%:latest}" || ollama pull "$m"
done

say "3) cluster$($CLUSTER && echo ' + kagent')"
minikube status >/dev/null 2>&1 \
  || minikube start --driver=docker --kubernetes-version=v1.37.0 \
       --cpus="$MINIKUBE_CPUS" --memory="$MINIKUBE_MEMORY" --disk-size=40g
minikube update-context >/dev/null 2>&1 || true   # new API port after a restart → refresh kubectl
# Cluster DNS → the Pi's Pi-hole (LAN router as fallback), as in WSL (hermes/wsl/setup.sh): the same
# names everywhere, and no dependence on how this distro's resolver treats the minikube bridge.
LAN_GW=$(ip route 2>/dev/null | awk '/^default/ {print $3; exit}')
[[ "$LAN_GW" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || LAN_GW=""
UPSTREAM="$PI_HOST${LAN_GW:+ $LAN_GW}"
if ! kubectl -n kube-system get configmap coredns -o jsonpath='{.data.Corefile}' | grep -q "forward \. $UPSTREAM "; then
  say "   cluster DNS → Pi-hole ($UPSTREAM)"
  CF=$(mktemp)
  kubectl -n kube-system get configmap coredns -o jsonpath='{.data.Corefile}' \
    | sed -E "s#forward \. [^{]+\{#forward . $UPSTREAM {\n           policy sequential#" > "$CF"
  kubectl -n kube-system create configmap coredns --from-file=Corefile="$CF" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  rm -f "$CF"
  kubectl -n kube-system rollout restart deploy/coredns >/dev/null
  kubectl -n kube-system rollout status deploy/coredns --timeout=120s >/dev/null
fi
if $CLUSTER; then
  if ! kubectl get namespace kagent >/dev/null 2>&1; then
    (cd hermes/kagent && OLLAMA_API_KEY=ollama kagent --config kagent-config.yaml install --namespace kagent)
  fi
  kubectl rollout status deployment/kagent-controller -n kagent --timeout=600s
fi

say "4) SSH key for the Pi ($PI_USER@$PI_HOST)"
mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
[[ -f "$KEY" ]] || ssh-keygen -t ed25519 -N '' -C "hermes-agent@$(hostname)" -f "$KEY"
ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=5 "$PI_USER@$PI_HOST" true </dev/null 2>/dev/null \
  || ssh-copy-id -i "$KEY.pub" "$PI_USER@$PI_HOST"
KH=$(mktemp); chmod 600 "$KH"; trap 'rm -f "$KH"' EXIT   # mktemp is 600 already; explicit
# newer OpenSSH (Arch's 10.x) also prints a "# host:22 SSH-2.0-…" comment on stdout: keep key lines only
ssh-keyscan -t ed25519 "$PI_HOST" 2>/dev/null | grep -v '^#' > "$KH" || true
[[ -s "$KH" ]] || die "can't read the Pi's host key from $PI_HOST"
if ! diff -q <(awk '{print $2, $3}' "$KH") <(awk '!/^#/ {print $2, $3}' hermes/ssh-mcp/known_hosts) >/dev/null; then
  echo "⚠ The Pi's SSH host key differs from hermes/ssh-mcp/known_hosts."
  echo "  That's expected only if the Pi was reinstalled. Otherwise something else answers on $PI_HOST."
  read -r -p "  Trust the new key? [y/N] " a; [[ "$a" =~ ^[Yy] ]] || exit 1
  echo "  (update hermes/ssh-mcp/known_hosts in git with: ssh-keyscan -t ed25519 $PI_HOST)"
fi

if $CLUSTER; then
  kubectl create namespace hermes-tools --dry-run=client -o yaml | kubectl apply -f -
  kubectl -n hermes-tools create secret generic hermes-ssh-key \
    --from-file=id_ed25519="$KEY" --from-file=known_hosts="$KH" --dry-run=client -o yaml | kubectl apply -f -
  # Hermes's GitHub tools (07-github-mcp). Skipped: a placeholder, because the Agent won't start while
  # its RemoteMCPServer "github" points at a missing secret; the GitHub tools just fail until a real
  # token replaces it (re-run, or the command in hermes/README.md). Same as hermes/wsl/setup.sh.
  gh_auth=$(kubectl -n kagent get secret github-mcp -o jsonpath='{.data.authorization}' 2>/dev/null | base64 -d 2>/dev/null || true)
  if [[ -z "$gh_auth" || "$gh_auth" == "Bearer none" ]]; then   # missing, or the placeholder from a skip
    T=""; read -rsp "GitHub token for Hermes (Enter = skip): " T || true; echo
    for ns in kagent hermes-tools; do
      kubectl -n "$ns" create secret generic github-mcp --from-literal=authorization="Bearer ${T:-none}" \
        --dry-run=client -o yaml | kubectl apply -f - >/dev/null
    done
    unset T
  fi
  unset gh_auth

  # 5b) memory on the Pi: kagent-db (hermes/kagent/use-shared-db.sh), shared with Windows' WSL. Not
  # fatal: without it this OS keeps its own memory. SHARED_MEMORY=no skips it.
  if [[ "${SHARED_MEMORY:-yes}" == yes ]]; then
    if ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=5 "$PI_USER@$PI_HOST" "docker inspect kagent-db" </dev/null >/dev/null 2>&1; then
      say "5b) Hermes's memory on the Pi (kagent-db)"
      PI_HOST=$PI_HOST PI_USER=$PI_USER KEY=$KEY bash hermes/kagent/use-shared-db.sh --fix-pending </dev/null \
        || echo -e "\033[0;33m⚠\033[0m memory stays on this PC for now; fix the line above, then: bash hermes/kagent/use-shared-db.sh"
    else
      echo "   (kagent-db isn't running on the Pi: memory stays on this PC. Later: bash hermes/kagent/use-shared-db.sh)"
    fi
  fi

  say "5) manifests"
  # 00: Ollama on the host, by name: host.minikube.internal, which minikube keeps in CoreDNS
  # (host-dns.sh puts it back if a hand-edited Corefile lost it)
  HOST_IP=$(minikube ssh -- getent hosts host.minikube.internal </dev/null 2>/dev/null | awk '{print $1; exit}' | tr -d '\r' || true)
  bash hermes/host-dns.sh "${HOST_IP:-192.168.49.1}"
  kubectl apply -f hermes/manifests/00-ollama-bridge.yaml
  # 04 reads the prompt from the ConfigMap hermes-prompt (systemPromptFrom). Applying it over a template
  # that still has the old inline prompt fails ("at most one of systemPrompt, systemPromptFrom"): drop it.
  if kubectl -n kagent get agenttemplate hermes-it -o jsonpath='{.spec.systemPrompt}' 2>/dev/null | grep -q .; then
    kubectl -n kagent patch agenttemplate hermes-it --type=json -p '[{"op":"remove","path":"/spec/systemPrompt"}]'
  fi
  # 06/07 before 04/05: the template names the playwright and github tool servers, and the Agent
  # isn't Ready while one of them is missing ("resolve RemoteMCPServer \"playwright\": not found")
  for f in 01-modelconfig 02-ssh-mcp 03-harness 06-playwright-mcp 07-github-mcp 04-agenttemplate 05-agent; do
    kubectl apply -f "hermes/manifests/$f.yaml"
  done
  kubectl -n hermes-tools rollout restart deploy/hermes-ssh
  kubectl -n hermes-tools rollout status deploy/hermes-ssh --timeout=240s
  kagent agent get hermes || true

  # Argo CD keeps the manifests equal to main from now on, as in WSL. Its read-only deploy key
  # (~/.ssh/argocd_homelab-as-code_ed25519) is the same on every OS of this PC: restore it rather than make
  # a new one, or add the new one on GitHub (printed at the end).
  # Gated on its repo server, not the namespace: a run that stopped mid-install applies it again
  if ! kubectl -n argocd get deploy argocd-repo-server >/dev/null 2>&1; then
    say "   Argo CD"
    kubectl create namespace argocd --dry-run=client -o yaml | kubectl apply -f - >/dev/null
    kubectl apply -n argocd --server-side -f https://raw.githubusercontent.com/argoproj/argo-cd/v3.6.3/manifests/install.yaml >/dev/null
  fi
  NEW_ARGO_KEY=false
  if [[ ! -f "$ARGO_KEY" ]]; then
    ssh-keygen -q -t ed25519 -N '' -C "argocd-hermes@$(hostname) (read-only deploy key)" -f "$ARGO_KEY"; NEW_ARGO_KEY=true
    # Shown now too, in case a later step stops the run: the next run finds the key and won't print it
    echo "   New Argo CD key: add it on GitHub (homelab-as-code → Settings → Deploy keys, write access OFF):"
    echo "   $(cat "$ARGO_KEY.pub")"
  fi
  kubectl -n argocd create secret generic repo-homelab-as-code --from-literal=type=git \
    --from-literal=url=git@github.com:your-github-user/homelab-as-code.git --from-file=sshPrivateKey="$ARGO_KEY" \
    --dry-run=client -o yaml | kubectl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml \
    | kubectl apply -f - >/dev/null
  kubectl -n argocd rollout status deploy/argocd-repo-server --timeout=300s >/dev/null
  kubectl apply -f hermes/argocd/hermes-app.yaml >/dev/null
fi

say "6) start at boot (user units; A2A on $LAN_IP:8083, cluster status on $LAN_IP:8084)"
U="$HOME/.config/systemd/user"
mkdir -p "$U/hermes-a2a.service.d" "$HOME/.local/bin"
install -m 755 hermes/status/hermes-status.py "$HOME/.local/bin/hermes-status.py"
for f in hermes/systemd/*.service; do
  sed "s/--address 10\.100\.102\.2/--address $LAN_IP/" "$f" > "$U/$(basename "$f")"
done
cp hermes/systemd/hermes-a2a.service.d/after-minikube.conf "$U/hermes-a2a.service.d/"
systemctl --user daemon-reload
systemctl --user enable --now minikube hermes-a2a hermes-ui hermes-status
systemctl --user restart hermes-status   # picks up a new script on a re-run
loginctl enable-linger "$USER" 2>/dev/null || sudo loginctl enable-linger "$USER"

if $FIREWALL && command -v ufw >/dev/null; then
  say "firewall (ufw)"
  sudo ufw allow from "$PI_HOST" to any port 11434 proto tcp
  sudo ufw allow from 192.168.49.0/24 to any port 11434 proto tcp
  sudo ufw allow from "$PI_HOST" to any port 8083 proto tcp
  sudo ufw allow from "$PI_HOST" to any port 8084 proto tcp
  sudo ufw deny 11434/tcp; sudo ufw deny 8083/tcp; sudo ufw deny 8084/tcp
fi

echo
if $CLUSTER; then
  # The agent's first start builds a snapshot ("golden build"): wait for Ready, say why not
  say "waiting for the Hermes agent (up to 10 min)"
  ready=""; t0=$(date +%s)
  while (( $(date +%s) - t0 < 600 )); do
    st=$(kubectl -n kagent get agent hermes \
          -o jsonpath='{range .status.conditions[?(@.type=="Ready")]}{.status}|{.reason}: {.message}{end}' 2>/dev/null || true)
    [[ "${st%%|*}" == True ]] && { ready=1; break; }
    echo "   … $(( $(date +%s) - t0 )) s: ${st#*|}" | cut -c1-170
    sleep 30
  done
  [[ -n "$ready" ]] || echo -e "\033[0;33m⚠\033[0m installed, but the Hermes agent isn't Ready: ${st#*|}" | cut -c1-300
  argo=$(kubectl -n argocd get application hermes -o jsonpath='{.status.sync.status}' 2>/dev/null || true)
  echo "   Argo CD sync: ${argo:-unknown}"
  if $NEW_ARGO_KEY; then
    echo "   New Argo CD key: add it on GitHub (homelab-as-code → Settings → Deploy keys, write access OFF):"
    echo "   $(cat "$ARGO_KEY.pub")"
  fi
fi
ok "Hermes is set up on $LAN_IP."
$FIREWALL || echo "  • firewall: re-run with --firewall, or allow 11434/tcp from $PI_HOST + 192.168.49.0/24 and 8083+8084/tcp from $PI_HOST only"
echo "  • on the Pi: HERMES_URL=http://$LAN_IP:8083 in scripts/gsbot/.env, then /fix → Restart"
