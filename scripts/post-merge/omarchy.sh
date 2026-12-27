#!/usr/bin/env bash
# Post-merge steps for the PC on Omarchy, from PRs #99-#143 (Nov 29 - Dec 5 2026).
#   bash scripts/post-merge/omarchy.sh
# Pulls the Ollama models, re-runs the Hermes installer with --firewall (#133) and the /pc power
# installer (#99). Both installers are safe to re-run. Then run cluster.sh for the Kubernetes part.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO"

echo "== Ollama models (#110, #122, #124, #130)"
command -v ollama >/dev/null || { echo "ollama is missing: run hermes/install.sh first"; exit 1; }
for m in qwen3:8b qwen3.5:9b nomic-embed-text; do
  if ollama list | awk 'NR>1{print $1}' | grep -qE "^${m}(:latest)?$"; then echo "  OK    $m"
  else echo "  pull  $m"; ollama pull "$m"; fi
done

echo "== Hermes installer with firewall rules (#133)"
bash hermes/install.sh --firewall

echo "== /pc power control (#99)"
sudo bash pc/install-linux.sh

echo
echo "Done. Next: bash scripts/post-merge/cluster.sh (Hermes cluster checks)."
