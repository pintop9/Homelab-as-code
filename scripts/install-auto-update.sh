#!/usr/bin/env bash
# Install an authenticated GitHub webhook receiver on the Pi. The same service is the
# self-healing fallback: every 5 minutes it checks GitHub's main with one `git ls-remote` and
# deploys only when the Pi is behind (PI_DEPLOY_FALLBACK_SECONDS, 0 turns it off).
# It also retires the old pi-auto-update timer and clears its failed state.
# Usage: sudo bash scripts/install-auto-update.sh [--remove]
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo: sudo bash $0"; exit 1; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME="$(stat -c %U "$REPO")"
UNIT=pi-github-webhook
SERVICE="${GSBOT_SERVICE:-gsbot}"
SYSTEMCTL="$(command -v systemctl)"
FALLBACK="${PI_DEPLOY_FALLBACK_SECONDS:-300}"
[[ "$FALLBACK" =~ ^[0-9]+$ ]] || { echo "✘ PI_DEPLOY_FALLBACK_SECONDS must be a number of seconds"; exit 1; }

# The old polling updater (pi-auto-update.timer/.service) is replaced by this service's own
# fallback check. Removing its files isn't enough: a run that failed stays listed as failed
# until its state is reset, so reset it too.
retire_old_timer() {
  systemctl disable --now pi-auto-update.timer pi-auto-update.service 2>/dev/null || true
  rm -f /etc/systemd/system/pi-auto-update.service /etc/systemd/system/pi-auto-update.timer
  systemctl daemon-reload
  systemctl reset-failed pi-auto-update.service pi-auto-update.timer 2>/dev/null || true
}

if [[ "${1:-}" == "--remove" ]]; then
  systemctl disable --now "$UNIT.service" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT.service" /etc/gsbot-webhook.env /etc/sudoers.d/gsbot-deploy
  retire_old_timer
  systemctl reset-failed "$UNIT.service" 2>/dev/null || true
  echo "✔ GitHub webhook receiver and its fallback check removed (the old polling timer too)."
  exit 0
fi
[[ "$USER_NAME" != root ]] || { echo "✘ Repo must be owned by a normal user."; exit 1; }

# Keep the same safe deploy prerequisites as the former timer installation.
if ! sudo -u "$USER_NAME" env GIT_TERMINAL_PROMPT=0 git -C "$REPO" fetch --quiet origin main 2>/tmp/aufetch.err; then
  echo "✘ '$USER_NAME' cannot fetch origin/main without a password:"
  sed 's/^/    /' /tmp/aufetch.err
  exit 1
fi
usermod -aG docker "$USER_NAME"
echo "$USER_NAME ALL=(root) NOPASSWD: $SYSTEMCTL restart $SERVICE" > /etc/sudoers.d/gsbot-deploy
chmod 440 /etc/sudoers.d/gsbot-deploy
visudo -cf /etc/sudoers.d/gsbot-deploy >/dev/null

if [[ -f /etc/gsbot-webhook.env ]]; then
  echo "✔ Keeping existing /etc/gsbot-webhook.env"
  # systemd lets this file override the unit's own PI_REPO_DIR, so a repo that moved
  # (e.g. ~/homelab-as-code → ~/Drive) would keep deploying the old path: point it here
  if [[ "$(grep -m1 '^PI_REPO_DIR=' /etc/gsbot-webhook.env | cut -d= -f2-)" != "$REPO" ]]; then
    { grep -v '^PI_REPO_DIR=' /etc/gsbot-webhook.env; printf 'PI_REPO_DIR=%s\n' "$REPO"; } > /etc/gsbot-webhook.env.new
    chmod 600 /etc/gsbot-webhook.env.new; mv -f /etc/gsbot-webhook.env.new /etc/gsbot-webhook.env
    echo "✔ /etc/gsbot-webhook.env now points at $REPO"
  fi
else
  SECRET="$(openssl rand -hex 32)"
  printf 'GITHUB_WEBHOOK_SECRET=%s\nGITHUB_WEBHOOK_REPOSITORY=your-github-user/homelab-as-code\nPI_REPO_DIR=%s\n' "$SECRET" "$REPO" > /etc/gsbot-webhook.env
  chown root:root /etc/gsbot-webhook.env
  chmod 600 /etc/gsbot-webhook.env
  echo
  echo "IMPORTANT — copy this webhook secret into GitHub:"
  echo "$SECRET"
  echo "GitHub repo → Settings → Webhooks → Add webhook → Secret"
  echo "Save the secret now; it is stored at /etc/gsbot-webhook.env."
fi

cat > "/etc/systemd/system/$UNIT.service" <<EOF
[Unit]
Description=Authenticated GitHub push webhook receiver for Pi deployment
After=network-online.target
Wants=network-online.target
# never give up restarting (the default stops after 5 quick failures and leaves it failed)
StartLimitIntervalSec=0

[Service]
Type=simple
User=$USER_NAME
EnvironmentFile=/etc/gsbot-webhook.env
Environment=PI_REPO_DIR=$REPO
Environment=GITHUB_WEBHOOK_HOST=127.0.0.1
# 8765 is the bot's /speedtest device page (systemd allows no comment after a value)
Environment=GITHUB_WEBHOOK_PORT=8766
# self-healing: check GitHub's main this often and deploy only if the Pi is behind (0 = off)
Environment=PI_DEPLOY_FALLBACK_SECONDS=$FALLBACK
WorkingDirectory=$REPO
ExecStart=/usr/bin/python3 $REPO/scripts/github_webhook.py
Restart=always
RestartSec=3
UMask=0077
# a deploy is mostly waiting on git and Docker: keep it out of the way of streaming
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7

[Install]
WantedBy=multi-user.target
EOF

retire_old_timer   # also reloads systemd, so the unit above is picked up
systemctl enable "$UNIT.service"
systemctl restart "$UNIT.service"   # a re-run picks up the new unit (port, paths)
echo
echo "✔ Webhook receiver: http://127.0.0.1:8766/github"
echo "✔ Health check:     http://127.0.0.1:8766/health"
if [[ "$FALLBACK" -gt 0 ]]; then
  echo "✔ Fallback: every ${FALLBACK}s it checks GitHub's main and deploys only if the Pi is behind."
else
  echo "✔ Fallback check off (PI_DEPLOY_FALLBACK_SECONDS=0): only webhooks deploy."
fi
echo "✔ Old pi-auto-update timer removed and its failed state cleared."
echo
HOOK_HOST="${PI_WEBHOOK_HOSTNAME:-dashboard.example.com}"
echo "NEXT: expose only this local service through your Cloudflare Tunnel (HTTPS):"
echo "  Zero Trust → Networks → Tunnels → pi → Public Hostname → Add"
echo "  hostname: $HOOK_HOST   path: ^/github\$"
echo "  service:  HTTP  localhost:8766"
echo "Then configure GitHub Actions secrets (repo Settings → Secrets and variables → Actions):"
echo "  PI_WEBHOOK_URL=https://$HOOK_HOST (no /github suffix)"
echo "  PI_WEBHOOK_SECRET=$(grep '^GITHUB_WEBHOOK_SECRET=' /etc/gsbot-webhook.env | cut -d= -f2-)"
echo "The workflow .github/workflows/pi-webhook-deploy.yml sends signed requests on pushes to main."
echo
echo "Logs: journalctl -u $UNIT -f"
