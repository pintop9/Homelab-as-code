#!/usr/bin/env bash
# Post-merge steps for the Hermes cluster (kagent), from PRs #114 and #124.
# Run where kubectl reaches the cluster: inside WSL on Windows, or on Omarchy.
#   bash scripts/post-merge/cluster.sh
set -uo pipefail
NS=kagent

command -v kubectl >/dev/null || { echo "kubectl is missing here. Run this inside WSL or on Omarchy."; exit 1; }
kubectl -n "$NS" get agents >/dev/null 2>&1 || { echo "Can't reach the cluster (is minikube up? minikube status)"; exit 1; }

echo "== Leftover hermes-alt objects (#124; Argo CD doesn't prune them)"
left="$(kubectl -n "$NS" get agent/hermes-alt agenttemplate/hermes-it-alt modelconfig/hermes-alt-ollama \
  --ignore-not-found -o name 2>/dev/null)"
if [[ -z "$left" ]]; then echo "  OK    none left"
else
  echo "$left" | sed 's/^/  found /'
  read -rp "  Delete them? [y/N] " a
  [[ "$a" =~ ^[Yy] ]] && kubectl -n "$NS" delete $left --ignore-not-found
fi

echo "== Agents ready (#114 snapshot rebuild, #124 Coder)"
kubectl -n "$NS" get agents -o custom-columns='NAME:.metadata.name,READY:.status.conditions[?(@.type=="Ready")].status' \
  | sed 's/^/  /'

echo "== github-mcp token for the Coder (#124)"
echo "  Can't be checked from here: GitHub doesn't show a fine-grained token's permissions."
echo "  github.com > Settings > Developer settings > Fine-grained tokens > the github-mcp token:"
echo "  add Contents: Read and write, and Pull requests: Read and write on your-github-user/homelab-as-code."
echo "  Keep the same token value, so the github-mcp Secret doesn't change."
