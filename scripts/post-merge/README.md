# Post-merge steps (PRs #99-#143, Nov 29 - Dec 5 2026)

The hand steps those PRs needed, one script per machine. Each one checks first, asks before it changes
anything, and is safe to re-run. None of them prints a secret.

| Machine | Run | What it does |
|---|---|---|
| Pi | `bash scripts/post-merge/pi.sh` | Checks `PLEX_TOKEN`, Radarr/Sonarr quality profile and Plex Watchlist list (#142), the router IP for Pi-hole (#138); offers to install picc (#135) and unattended-upgrades (#120) |
| Windows (Admin PowerShell) | `powershell -ExecutionPolicy Bypass -File scripts\post-merge\windows.ps1` | Re-runs `hermes\wsl\install.ps1` and `pc\install-windows.ps1`, pulls missing Ollama models, then `wsl --shutdown` |
| Omarchy | `bash scripts/post-merge/omarchy.sh` | Pulls Ollama models, re-runs `hermes/install.sh --firewall` and `pc/install-linux.sh` |
| Cluster (WSL or Omarchy) | `bash scripts/post-merge/cluster.sh` | Deletes leftover `hermes-alt` objects (asks first), shows which agents are Ready |

Not scriptable:
- **Coder's GitHub token (#124):** add Contents and Pull requests (Read and write) to the `github-mcp`
  fine-grained token on github.com. GitHub doesn't expose a token's permissions, so no script can check it.
- **Telegram:** `/plexwl` to see the setup result; `/ai model auto` if `/ai model` still shows `mistral:7b` (#116).
- After `windows.ps1`, reboot once to confirm WSL starts at boot (#111).
