#!/usr/bin/env bash
# Post-merge steps for the Pi, from PRs #99-#143 (Nov 29 - Dec 5 2026).
# Run on the Pi as the bot's user (admin), from anywhere:
#   bash scripts/post-merge/pi.sh
# Safe to re-run: it checks first and asks before it changes anything. Never prints a secret.
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="$REPO/scripts/gsbot/.env"
APPDATA="${ARR_APPDATA:-/mnt/HDD/appdata}"
TODO=()

ok()   { echo "  OK    $*"; }
warn() { echo "  TODO  $*"; TODO+=("$*"); }
ask()  { local a; read -rp "  $* [y/N] " a; [[ "$a" =~ ^[Yy] ]]; }
envval() { [[ -f "$ENV_FILE" ]] && grep -E "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '"'"'"; }

echo "== Plex watchlist via Radarr/Sonarr (#142)"
if [[ -n "$(envval PLEX_TOKEN)" ]]; then ok "PLEX_TOKEN is set in scripts/gsbot/.env"
else warn "PLEX_TOKEN is empty in scripts/gsbot/.env (Plex Web > a movie > ... > Get Info > View XML > X-Plex-Token in the URL)"; fi

want="$(envval ARR_QUALITY_PROFILE)"
for app in radarr:7878 sonarr:8989; do
  name="${app%%:*}"; port="${app##*:}"; up="${name^^}"
  url="$(envval "${up}_URL")"; url="${url:-http://127.0.0.1:$port}"
  key="$(envval "${up}_API_KEY")"
  if [[ -z "$key" && -r "$APPDATA/$name/config/config.xml" ]]; then
    key="$(sed -n 's:.*<ApiKey>\([^<]*\)</ApiKey>.*:\1:p' "$APPDATA/$name/config/config.xml" | head -1)"
  fi
  if [[ -z "$key" ]]; then warn "$name: no API key (set ${up}_API_KEY or make $APPDATA/$name/config/config.xml readable)"; continue; fi
  # The key goes to python through the environment (readable only by this user), never in argv.
  res="$(ARR_KEY="$key" ARR_BASE="$url" ARR_WANT="$want" python3 - <<'PYEOF'
import json, os, urllib.request
base, key, want = os.environ["ARR_BASE"].rstrip("/"), os.environ["ARR_KEY"], os.environ["ARR_WANT"]
def get(path):
    req = urllib.request.Request(base + "/api/v3/" + path, headers={"X-Api-Key": key})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)
try:
    profiles = {p["id"]: p["name"] for p in get("qualityprofile")}
    lists = [l for l in get("importlist") if l.get("implementation") == "PlexImport"]
except Exception as e:
    print("TODO\tno answer (%s)" % type(e).__name__); raise SystemExit
names = list(profiles.values())
if lists:
    l = lists[0]
    used = profiles.get(l.get("qualityProfileId"), "?")
    if not (l.get("enabled", True) and l.get("enableAutomaticAdd", True)):
        print("TODO\tthe Plex Watchlist list is disabled: turn it on in Settings > Import Lists")
    else:
        print("OK\tPlex Watchlist list is on")
    if want and used != want:
        print("TODO\tthe list uses profile '%s', not ARR_QUALITY_PROFILE='%s'. The bot doesn't change an existing list: edit it in Settings > Import Lists" % (used, want))
    else:
        print("OK\tthe list uses profile '%s'" % used)
else:
    print("TODO\tno Plex Watchlist list yet. In Telegram: /plexwl > Run setup again")
    if want:
        print(("OK\tsetup will use profile '%s'" if want in names else "TODO\tARR_QUALITY_PROFILE='%s' doesn't exist. Profiles: " + ", ".join(names)) % want)
    else:
        pick = next((n for n in names if "1080" in n), names[0] if names else "?")
        print("OK\tsetup will use profile '%s'" % pick)
PYEOF
)"
  while IFS=$'\t' read -r kind msg; do
    [[ -z "$kind" ]] && continue
    if [[ "$kind" == OK ]]; then ok "$name: $msg"; else warn "$name: $msg"; fi
  done <<<"$res"
done
echo "  NOTE  the first sync adds everything already on your Plex watchlist. Trim it first if needed."

echo "== Pi-hole .home forwarding (#138)"
gw="$(ip route 2>/dev/null | awk '/^default/{print $3; exit}')"
[[ "$gw" == "192.168.1.1" ]] && ok "router is 192.168.1.1, matches FTLCONF_dns_revServers" \
  || warn "router is '$gw', not 192.168.1.1: fix FTLCONF_dns_revServers in docker-compose.yml + helm values"

echo "== picc terminal dashboard (#135, #136, #139)"
if command -v picc >/dev/null || [[ -x "$HOME/.local/bin/picc" ]]; then ok "picc is installed"
elif ask "picc isn't installed. Install it now?"; then bash "$REPO/picc/install.sh" && ok "picc installed"
else warn "picc not installed (optional): picc/install.sh"; fi

echo "== Security updates (#120 finding)"
uu_on() { dpkg -s unattended-upgrades >/dev/null 2>&1 \
  && [[ "$(apt-config dump APT::Periodic::Unattended-Upgrade 2>/dev/null | grep -o '"[0-9]*"' | tr -d '"')" == 1 ]] \
  && systemctl is-enabled --quiet apt-daily-upgrade.timer 2>/dev/null; }
if uu_on; then ok "automatic security updates are on (APT::Periodic::Unattended-Upgrade=1, apt-daily-upgrade.timer)"
elif ask "Automatic security updates are off. Turn them on (installs unattended-upgrades, sudo)?"; then
  sudo apt-get install -y unattended-upgrades \
    && printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' \
       | sudo tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null \
    && sudo systemctl enable --now apt-daily.timer apt-daily-upgrade.timer
  uu_on && ok "automatic security updates on" || warn "automatic security updates still off"
else warn "automatic security updates are off (optional)"; fi
pending="$(apt-get -s upgrade 2>/dev/null | grep -ci '^Inst.*securi')"
[[ "${pending:-0}" -gt 0 ]] && echo "  INFO  $pending security updates pending (sudo apt upgrade)"

echo
echo "== In Telegram (can't be scripted)"
echo "  - /plexwl : check both apps show the setup done"
echo "  - /ai model : if it says 'your choice (mistral:7b)', send /ai model auto (#116)"
echo
if ((${#TODO[@]})); then echo "Still to do:"; printf '  - %s\n' "${TODO[@]}"; else echo "Pi: all checks passed."; fi
