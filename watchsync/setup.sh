#!/usr/bin/env bash
# ==============================================================================
#  watchsync/setup.sh — turn on watch sync between Jellyfin and Plex
#
#    watchsync/setup.sh            ask for the tokens once, then start it
#    watchsync/setup.sh --reset    ask again (new token, other user names), ignoring the bot's .env
#
#  Reuses PLEX_TOKEN and JELLYFIN_API_KEY from scripts/gsbot/.env (or .env) when they are set.
#
#  Writes watchsync/watchsync.env (git-ignored, private), adds "watchsync" to
#  COMPOSE_PROFILES in .env so the auto-update keeps it running, and starts the
#  container. Safe to re-run: with watchsync.env already there it only makes sure
#  the profile is on and the container runs (e.g. after the profile was turned off).
#  Run it on the machine with Plex and Jellyfin, as your normal user.
# ==============================================================================
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
# shellcheck source=../scripts/roles.sh
source "$REPO/scripts/roles.sh"
ROOT_ENV="$REPO/.env"
ENV_FILE="$REPO/watchsync/watchsync.env"
IMAGE=luigi311/jellyplex-watched:latest
PLEX=http://127.0.0.1:32400
JELLYFIN=http://127.0.0.1:8096

say()  { echo -e "\033[1;36m▸\033[0m $*"; }
ok()   { echo -e "\033[0;32m✔\033[0m $*"; }
warn() { echo -e "\033[1;33m⚠\033[0m $*"; }
die()  { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }

RESET=false
case "${1:-}" in
  --reset) RESET=true ;;
  -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
  "") ;;
  *) die "unknown option: $1 (see --help)" ;;
esac
[[ $EUID -ne 0 ]] || die "Run as your normal user (not sudo): watchsync/setup.sh"
command -v docker >/dev/null || die "docker is not installed here"
command -v python3 >/dev/null || die "python3 is needed"

# --- 1) tokens and user names → watchsync.env (only when missing or --reset) ---
if [[ -f "$ENV_FILE" ]] && ! $RESET; then
  ok "watchsync/watchsync.env exists (use --reset to enter new tokens)"
else
  curl -fsS -m 5 -o /dev/null "$PLEX/identity" || warn "Plex doesn't answer on $PLEX (is the media-server role on here?)"
  curl -fsS -m 5 -o /dev/null "$JELLYFIN/health" || warn "Jellyfin doesn't answer on $JELLYFIN"

  # Reuse what the bot already has (scripts/gsbot/.env, then the repo's .env); ask only for what's missing.
  # --reset always asks.
  # The values are read here, never printed.
  envget() {
    local f v
    for f in "$REPO/scripts/gsbot/.env" "$ROOT_ENV"; do
      [[ -r "$f" ]] || continue
      v=$(grep -E "^$1=" "$f" | tail -1 | cut -d= -f2- | tr -d "\"'[:space:]") || true
      [[ -n "$v" ]] && { printf '%s' "$v"; return 0; }
    done
    return 0
  }
  PLEX_TOKEN=""; $RESET || PLEX_TOKEN=$(envget PLEX_TOKEN)
  if [[ -n "$PLEX_TOKEN" ]]; then
    ok "Plex token: using PLEX_TOKEN from the bot's .env"
  else
    say "Plex token. Press Enter to get one: you type a 4-letter code at https://plex.tv/link"
    read -rsp "  Plex token (hidden, Enter = link with a code): " PLEX_TOKEN; echo
  fi
  if [[ -z "$PLEX_TOKEN" ]]; then
    PLEX_TOKEN=$(docker run --rm "$IMAGE" login plex) || die "Plex login didn't finish"
    PLEX_TOKEN=$(tr -d '[:space:]' <<<"$PLEX_TOKEN")
  fi
  [[ -n "$PLEX_TOKEN" ]] || die "no Plex token"

  JF_KEY=""; $RESET || JF_KEY=$(envget JELLYFIN_API_KEY)
  if [[ -n "$JF_KEY" ]]; then
    ok "Jellyfin API key: using JELLYFIN_API_KEY from the bot's .env"
  else
    say "Jellyfin API key: Jellyfin → Dashboard → API Keys → + (name it watchsync)"
    read -rsp "  Jellyfin API key (hidden): " JF_KEY; echo
  fi
  [[ -n "$JF_KEY" ]] || die "no Jellyfin API key"

  # Who is who: the Plex account's name, and the Jellyfin users (checks both tokens too).
  # The secret header goes to curl on stdin (-H @-), never on its command line, where
  # any other user of this machine could read it in the process list.
  PLEX_USER=$(printf 'X-Plex-Token: %s\n' "$PLEX_TOKEN" \
    | curl -fsS -m 10 -H "Accept: application/json" -H @- https://plex.tv/api/v2/user 2>/dev/null \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("username") or d.get("title") or "")' 2>/dev/null) \
    || PLEX_USER=""
  [[ -n "$PLEX_USER" ]] && ok "Plex token works: account $PLEX_USER" || warn "couldn't check the Plex token with plex.tv"
  JF_USERS=$(printf 'Authorization: MediaBrowser Token="%s"\n' "$JF_KEY" \
    | curl -fsS -m 10 -H @- "$JELLYFIN/Users" 2>/dev/null \
    | python3 -c 'import json,sys; print("\n".join(u["Name"] for u in json.load(sys.stdin)))' 2>/dev/null) \
    || JF_USERS=""
  if [[ -n "$JF_USERS" ]]; then ok "Jellyfin key works: users $(paste -sd, - <<<"$JF_USERS" | sed 's/,/, /g')"
  else warn "couldn't check the Jellyfin key on $JELLYFIN"; fi

  # Same name on both = matched by itself. Otherwise map the Plex owner to a Jellyfin user.
  [[ -n "$PLEX_USER" ]] || read -rp "  Your Plex user name: " PLEX_USER
  [[ -n "$PLEX_USER" ]] || die "no Plex user name"
  DEF=$(grep -ixF -- "$PLEX_USER" <<<"$JF_USERS" | head -1 || true)
  [[ -n "$DEF" ]] || DEF=$(head -1 <<<"$JF_USERS")
  read -rp "  Your Jellyfin user name [${DEF}]: " JF_USER
  JF_USER=${JF_USER:-$DEF}
  [[ -n "$JF_USER" ]] || die "no Jellyfin user name"

  # Libraries sync by name (case doesn't matter). Where the movie or TV library is called
  # differently on the two (Plex "TV Shows", Jellyfin "Shows"), map the pair.
  PLEX_LIBS=$(printf 'X-Plex-Token: %s\n' "$PLEX_TOKEN" \
    | curl -fsS -m 10 -H "Accept: application/json" -H @- "$PLEX/library/sections" 2>/dev/null) || PLEX_LIBS=""
  JF_LIBS=$(printf 'Authorization: MediaBrowser Token="%s"\n' "$JF_KEY" \
    | curl -fsS -m 10 -H @- "$JELLYFIN/Library/VirtualFolders" 2>/dev/null) || JF_LIBS=""

  umask 077
  PLEX_TOKEN="$PLEX_TOKEN" JF_KEY="$JF_KEY" PLEX_USER="$PLEX_USER" JF_USER="$JF_USER" \
  PLEX_LIBS="$PLEX_LIBS" JF_LIBS="$JF_LIBS" python3 - "$ENV_FILE" <<'PY'
import json, os, sys
e = os.environ
lines = ["# Written by watchsync/setup.sh. Never commit or share this file.",
         "JPW_SERVER_TOKENS=" + json.dumps({"plex-pi": e["PLEX_TOKEN"], "jellyfin-pi": e["JF_KEY"]})]
if e["PLEX_USER"].casefold() != e["JF_USER"].casefold():
    lines.append("JPW_USER_MAPPINGS=" + json.dumps([{
        "canonical": e["JF_USER"],
        "aliases": [{"server": "plex-pi", "username": e["PLEX_USER"]},
                    {"server": "jellyfin-pi", "username": e["JF_USER"]}]}]))

def libs(raw, plex):
    """[(name, "movie"|"show"|None)] or None when the server couldn't be read."""
    try:
        d = json.loads(raw)
        if plex:
            return [(x["title"], x.get("type")) for x in d["MediaContainer"].get("Directory", [])]
        kind = {"movies": "movie", "tvshows": "show"}
        return [(x["Name"], kind.get(x.get("CollectionType"))) for x in d]
    except Exception:
        return None

plex, jf = libs(e["PLEX_LIBS"], True), libs(e["JF_LIBS"], False)
maps = []
if plex is None or jf is None:
    print("⚠ couldn't list the libraries: ones named differently on Plex and Jellyfin won't sync"
          " (see JPW_LIBRARY_MAPPINGS in watchsync/watchsync.env.example)", file=sys.stderr)
else:
    for kind, canonical in (("movie", "movies"), ("show", "shows")):
        p = [n for n, k in plex if k == kind]
        j = [n for n, k in jf if k == kind]
        jf_names = {n.casefold() for n in j}
        p_alone = [n for n in p if n.casefold() not in jf_names]
        j_alone = [n for n in j if n.casefold() not in {x.casefold() for x in p}]
        if len(p_alone) == 1 and len(j_alone) == 1:
            maps.append({"canonical": canonical,
                         "aliases": [{"server": "plex-pi", "library": p_alone[0]},
                                     {"server": "jellyfin-pi", "library": j_alone[0]}]})
            print(f"✔ library Plex \"{p_alone[0]}\" ⇄ Jellyfin \"{j_alone[0]}\"", file=sys.stderr)
        elif p_alone or j_alone:
            print(f"⚠ {kind} libraries with no same-named partner, not synced: "
                  f"Plex {p_alone or '-'}, Jellyfin {j_alone or '-'}"
                  " (map them with JPW_LIBRARY_MAPPINGS in watchsync/watchsync.env)", file=sys.stderr)
if maps:
    lines.append("JPW_LIBRARY_MAPPINGS=" + json.dumps(maps))
open(sys.argv[1], "w").write("\n".join(lines) + "\n")
PY
  chmod 600 "$ENV_FILE"; umask 022
  ok "watchsync/watchsync.env written (private): Plex $PLEX_USER ⇄ Jellyfin $JF_USER"
fi

# --- 2) profile on, so `docker compose up -d` and the auto-update keep it running ---
PROFILES=$(env_get "$ROOT_ENV" COMPOSE_PROFILES)
if [[ ",$PROFILES," != *",watchsync,"* ]]; then
  env_set "$ROOT_ENV" COMPOSE_PROFILES "${PROFILES:+$PROFILES,}watchsync"
  ok "COMPOSE_PROFILES=$(env_get "$ROOT_ENV" COMPOSE_PROFILES)"
fi

# --- 3) start (or restart with the new tokens) ---
docker compose up -d --force-recreate watchsync
ok "watchsync is running. First pass now, then every 30 minutes."
echo "  What it did: docker logs --tail 40 watchsync   ·   items it changed: /mnt/HDD/appdata/watchsync/mark.log"
