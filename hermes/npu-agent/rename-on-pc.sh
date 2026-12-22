#!/usr/bin/env bash
# ==============================================================================
#  hermes/npu-agent/rename-on-pc.sh: the WSL half of rename-on-pc.ps1 (old "backup Hermes" -> NPU agent)
#
#    bash hermes/npu-agent/rename-on-pc.sh        (rename-on-pc.ps1 runs it; safe to re-run)
#
#  1. systemd user unit hermes-ovms-relay -> npu-ovms-relay (same relay, new name)
#  2. kagent: apply hermes/npu-agent (Agent npu-agent, AgentTemplate npu-agent, ConfigMap npu-agent-prompt),
#     then remove the old Agent hermes / AgentTemplate hermes-backup / ConfigMap hermes-backup-prompt.
#     The old Agent goes only if it uses the hermes-backup template (never a main Hermes), and its
#     finalizer is cleared first, with the controller left as it is: while this kagent points at the Pi,
#     a controller finalizing "hermes" would delete the MAIN Hermes's agent row in the shared kagent-db.
#  Doesn't start the kagent controller and doesn't touch the Pi.
# ==============================================================================
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
export PATH="$HOME/.local/bin:$PATH"
NS=kagent
say() { echo -e "\033[1;36m▸\033[0m $*"; }
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }
command -v kubectl >/dev/null || die "kubectl is missing (install.ps1 -NpuAgent installs it)"
kubectl get ns "$NS" >/dev/null 2>&1 || die "no kagent here (is minikube up? systemctl --user status minikube)"

# ------------------------------------------------------------------ 1) relay unit
U="$HOME/.config/systemd/user"; BIN="$HOME/.local/bin"
if [[ -f "$U/hermes-ovms-relay.service" ]]; then
  say "relay unit hermes-ovms-relay -> npu-ovms-relay"
  sed 's/hermes-ovms-relay/npu-ovms-relay/g; s/(backup Hermes)/(NPU agent)/' "$U/hermes-ovms-relay.service" > "$U/npu-ovms-relay.service"
  [[ -f "$BIN/hermes-ovms-relay" ]] && mv -f "$BIN/hermes-ovms-relay" "$BIN/npu-ovms-relay"
  systemctl --user disable --now hermes-ovms-relay >/dev/null 2>&1 || true   # frees 192.168.49.1:8765
  rm -f "$U/hermes-ovms-relay.service"
  systemctl --user daemon-reload
  systemctl --user enable --now npu-ovms-relay >/dev/null 2>&1
fi
[[ -f "$U/npu-ovms-relay.service" ]] || die "no npu-ovms-relay unit: run hermes/wsl/install.ps1 -NpuAgent"
systemctl --user restart npu-ovms-relay
sleep 2
[[ "$(systemctl --user is-active npu-ovms-relay)" == active ]] || die "npu-ovms-relay isn't running: journalctl --user -u npu-ovms-relay -n 20"
ok "relay npu-ovms-relay active"

# ------------------------------------------------------------------ 2) kagent resources
say "kagent: Agent npu-agent (hermes/npu-agent overlay)"
kubectl kustomize --load-restrictor LoadRestrictionsNone "$REPO/hermes/npu-agent" | kubectl apply -f - >/dev/null
ok "applied: Agent npu-agent, AgentTemplate npu-agent, ConfigMap npu-agent-prompt"

tpl=$(kubectl -n "$NS" get agent hermes -o jsonpath='{.spec.template.ref.name}' 2>/dev/null || true)
if [[ "$tpl" == hermes-backup ]]; then
  say "removing the old Agent hermes (finalizer cleared first, so the shared DB's hermes row stays)"
  kubectl -n "$NS" patch agent hermes --type=merge -p '{"metadata":{"finalizers":null}}' >/dev/null
  kubectl -n "$NS" delete agent hermes --wait=true --timeout=60s >/dev/null
  ok "old Agent hermes removed"
elif [[ -n "$tpl" ]]; then
  echo "   Agent hermes uses template '$tpl', not hermes-backup: left alone (a main Hermes?)"
fi
for kind_name in agenttemplate/hermes-backup configmap/hermes-backup-prompt; do
  if kubectl -n "$NS" get "$kind_name" >/dev/null 2>&1; then
    kubectl -n "$NS" patch "$kind_name" --type=merge -p '{"metadata":{"finalizers":null}}' >/dev/null
    kubectl -n "$NS" delete "$kind_name" --wait=true --timeout=60s >/dev/null
    ok "removed $kind_name"
  fi
done

replicas=$(kubectl -n "$NS" get deploy kagent-controller -o jsonpath='{.spec.replicas}')
echo "   kagent controller: $replicas replicas (unchanged). npu-agent turns Ready the next time it runs:"
echo "   bash hermes/npu-agent/shared-db.sh test   (checks pg_stat_activity first, ends at 0 replicas)"
