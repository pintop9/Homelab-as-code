#!/usr/bin/env bash
# hermes/host-dns.sh <host-ip>: make sure cluster DNS (CoreDNS) answers host.minikube.internal.
# 00-ollama-bridge.yaml points the Ollama Service at that name. minikube adds it on every start,
# but a Corefile replaced by hand can lose it. Safe to re-run: does nothing when the name is there.
# Used by hermes/install.sh (Linux) and hermes/wsl/setup.sh (WSL).
set -euo pipefail
IP=${1:?usage: host-dns.sh <host-ip>}
[[ "$IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || { echo "host-dns.sh: not an IPv4 address: '$IP'" >&2; exit 1; }
cf=$(kubectl -n kube-system get configmap coredns -o jsonpath='{.data.Corefile}')
grep -q 'host\.minikube\.internal' <<<"$cf" && exit 0
echo "   cluster DNS: host.minikube.internal → $IP (it was missing)"
t=$(mktemp); trap 'rm -f "$t"' EXIT
sed -E "0,/^( *)forward \./s##\1hosts {\n\1   $IP host.minikube.internal\n\1   fallthrough\n\1}\n\1forward .#" <<<"$cf" > "$t"
grep -q 'host\.minikube\.internal' "$t" || { echo "host-dns.sh: no 'forward .' line in the Corefile to put it before" >&2; exit 1; }
kubectl -n kube-system create configmap coredns --from-file=Corefile="$t" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl -n kube-system rollout restart deploy/coredns >/dev/null
kubectl -n kube-system rollout status deploy/coredns --timeout=120s >/dev/null
