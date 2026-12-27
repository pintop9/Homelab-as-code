#!/usr/bin/env bash
# shellcheck disable=SC2016,SC2034  # each check is a single-quoted string that check() evals
# ==============================================================================
#  test-pi-deploy-pihole.sh: runs the REAL scripts/pi-deploy.sh against a temp clone
#  (origin = a local bare repo) with real Docker, and checks its Pi-hole gate:
#   (i)   a good Pi-hole change is tested, swapped in, and DNS answers through it;
#         an unchanged Pi-hole is neither retested nor recreated
#   (ii)  a broken change (FTL ignores a setting) keeps the live Pi-hole, says why,
#         still applies the rest, and isn't retried until the definition changes
#   (iii) DNS failing after the swap (a `dig` shadowed on PATH) rolls back to the
#         previous definition and image, DNS answers again, the new one is rejected
#
#  Usage: bash scripts/ci/tests/test-pi-deploy-pihole.sh   (needs Docker, ports 53 and 8053 free,
#  no container named pihole, the image pihole/pihole:2026.11.0; it pulls nothing)
#  Env: KEEP=1 keeps the temp folder for a look afterwards.
# ==============================================================================
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
BASE_IMAGE=pihole/pihole:2026.11.0

die() { echo "✘ $*"; exit 1; }
# the stand-in service of the dns role, put right under `services:`: the file goes on with other
# top-level keys (networks:), so appending it at the end would land it outside services
add_ci_other() {   # add_ci_other <docker-compose.yml>
  grep -q '^services:$' "$1" || die "$1 has no top-level services: line"
  sed -i '/^services:$/r /dev/stdin' "$1" <<'EOF'
  # test fixture: another service of the dns role, so "the rest is still applied" shows
  ci-other:
    image: pihole/pihole:2026.11.0
    profiles: ["dns"]
    entrypoint: ["sleep", "infinity"]
    healthcheck:
      disable: true            # the image's own check needs FTL, which "sleep" doesn't run
    labels:
      - ci.rev=0

EOF
}
# only the fixture edit, on a copy (scripts/tests/test_pihole_test_checks.py; needs no Docker)
if [[ "${1:-}" == --add-fixture ]]; then add_ci_other "$2"; exit 0; fi
docker info >/dev/null 2>&1 || die "Docker isn't reachable"
docker image inspect "$BASE_IMAGE" >/dev/null 2>&1 || die "needs $BASE_IMAGE locally (docker pull $BASE_IMAGE)"
! docker inspect pihole >/dev/null 2>&1 || die "a container named pihole exists; this test would replace it. Not on the live Pi."
python3 -c '
import socket
for t in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
    for p in (53, 8053):
        s = socket.socket(socket.AF_INET, t); s.bind(("0.0.0.0", p)); s.close()' 2>/dev/null \
  || die "ports 53 and 8053 must be free (the deploy checks DNS on port 53)"

T=$(mktemp -d /tmp/pi-deploy-pihole.XXXXXX)
# Namespace every Docker resource to this run; cleanup must never touch a user's
# pre-existing project, network, or image tag.
# (lower case: Docker image and Compose project names allow no capitals; the tag stays a version,
# since the Pi-hole test refuses an image without one)
RUN_SUFFIX=$(tr 'A-Z' 'a-z' <<<"${T##*.}")
FIXTURE_IMAGE="pihole-ci-fixture-$RUN_SUFFIX/pihole:2026.11.99"
PROJECT="pihole-deploy-test-$RUN_SUFFIX"
cleanup() {
  for c in $(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT"); do docker rm -fv "$c" >/dev/null 2>&1 || true; done
  docker network rm "${PROJECT}_default" >/dev/null 2>&1 || true
  [[ -z "$FIXTURE_SRC" ]] || docker rm -f "$FIXTURE_SRC" >/dev/null 2>&1 || true   # only the one this run made
  docker rmi "$FIXTURE_IMAGE" >/dev/null 2>&1 || true
  if [[ "${KEEP:-0}" == 1 ]]; then echo "kept $T"; else rm -rf "$T"; fi
}
FIXTURE_SRC=""
trap cleanup EXIT

# a second image ID for the same Pi-hole, without the network (docker commit adds a layer)
FIXTURE_SRC=$(docker create "$BASE_IMAGE")
docker commit --change 'LABEL pihole-ci-fixture=1' "$FIXTURE_SRC" "$FIXTURE_IMAGE" >/dev/null
docker rm -f "$FIXTURE_SRC" >/dev/null; FIXTURE_SRC=""

# ── the repo as it is now (tracked + new files), plus a stand-in service of the dns role
git init -q --bare --initial-branch=main "$T/origin.git"
git clone -q "$T/origin.git" "$T/dev" 2>/dev/null
(cd "$SRC" && git ls-files -co --exclude-standard -z | xargs -0 cp -a --parents -t "$T/dev")
add_ci_other "$T/dev/docker-compose.yml"
G() { git -C "$T/dev" -c user.name=ci -c user.email=ci@localhost "$@"; }
commit() { G commit -qam "$1"; G push -q origin HEAD:main 2>/dev/null; }
G checkout -q -B main; G add -A; commit "fixture: the repo as it is now"
setcompose() { sed -i "$1" "$T/dev/docker-compose.yml"; }

PI="$T/$PROJECT"
git clone -q "$T/origin.git" "$PI" 2>/dev/null
printf 'PI_ROLES=dns\nCOMPOSE_PROFILES=dns\n' > "$PI/.env"
mkdir -p "$T/etc-pihole" "$PI/scripts/gsbot"
# the machine's own override: Pi-hole's data in a temp folder
cat > "$PI/docker-compose.override.yml" <<EOF
services:
  pihole:
    volumes: !override
      - $T/etc-pihole:/etc/pihole
EOF
printf 'TELEGRAM_BOT_TOKEN=x\nTELEGRAM_ALLOWED_USER_ID=1\n' > "$PI/scripts/gsbot/.env"

# fake curl (the deploy's only use is Telegram) records every message
mkdir -p "$T/bin" "$T/bin-baddns"
cat > "$T/bin/curl" <<EOF
#!/usr/bin/env bash
for a in "\$@"; do [[ "\$a" == text=* ]] && { printf '%s\n---\n' "\${a#text=}" >> "$T/notify.log"; }; done
exit 0
EOF
# (iii): dig sees no answer while the live Pi-hole runs the marked definition, real answers otherwise
cat > "$T/bin-baddns/dig" <<EOF
#!/usr/bin/env bash
docker inspect -f '{{json .Config.Env}}' pihole 2>/dev/null | grep -q 'FTLCONF_dns_blockTTL=3' && exit 9
srv=""; name=""
for a in "\$@"; do case "\$a" in @*) srv=\${a#@} ;; +*|A) ;; *) name=\$a ;; esac; done
bash "$PI/scripts/ci/pihole-test.sh" --query "\$srv" 53 "\$name" | grep -E '^[0-9]+\.' || true
EOF
# (iv): "docker compose -f <repo>/docker-compose.yml up ... pihole" (the swap, not the rollback, which reads
# its compose file from stdin) fails while $T/upfail holds a count above 0, as a busy port would
mkdir -p "$T/bin-upfail"
cat > "$T/bin-upfail/docker" <<EOF
#!/usr/bin/env bash
if [[ "\$*" == "compose -f $PI/docker-compose.yml "*" up "*pihole ]] && (( \$(cat "$T/upfail" 2>/dev/null || echo 0) > 0 )); then
  echo \$(( \$(cat "$T/upfail") - 1 )) > "$T/upfail"
  echo "Error response from daemon: port is already allocated (test stand-in)" >&2; exit 1
fi
exec "$(command -v docker)" "\$@"
EOF
chmod +x "$T/bin/curl" "$T/bin-baddns/dig" "$T/bin-upfail/docker"

export PI_REPO_DIR="$PI" XDG_STATE_HOME="$T/state" COMPOSE_PROFILES=dns PIHOLE_TEST_UPSTREAM=0 \
  PIHOLE_TEST_SETTLE=5 PIHOLE_DNS_WAIT=30 GSBOT_SERVICE=pihole-deploy-test-none
deploy() {   # deploy <log name> [extra PATH dir]: the real script, as the timer runs it
  local p="$T/bin:$PATH"; [[ -n "${2:-}" ]] && p="$2:$p"
  if PATH="$p" bash "$PI/scripts/pi-deploy.sh" > "$T/$1.log" 2>&1; then rc=0; else rc=$?; fi
  sed 's/^/    | /' "$T/$1.log"
}
FAILS=0
check() { if eval "$2"; then echo "  ✔ $1"; else echo "  ✘ $1"; FAILS=$((FAILS + 1)); fi; }
cid() { docker inspect -f '{{.Id}}' "$1" 2>/dev/null || echo none; }
env_of() { docker inspect -f '{{json .Config.Env}}' pihole 2>/dev/null; }
dns() { bash "$PI/scripts/ci/pihole-test.sh" --query "$1" 53 pi.hole 2>/dev/null | grep -qE '^[0-9]+\.'; }
lan() { hostname -I | awk '{print $1}'; }
dns_both() { local t0=$SECONDS; while ((SECONDS - t0 < 60)); do dns 127.0.0.1 && dns "$(lan)" && return 0; sleep 2; done; return 1; }
phash() { docker compose -p "$PROJECT" --project-directory "$PI" -f - -f "$PI/docker-compose.override.yml" config --hash pihole | awk '{print $2}'; }
applied() { cat "$T/state/pi-deploy-applied"; }
live_hash() { docker inspect -f '{{index .Config.Labels "com.docker.compose.config-hash"}}' pihole; }
notes() { cat "$T/notify.log" 2>/dev/null || true; }

echo "── setup: the live Pi-hole, as the owner started it"
docker compose -p "$PROJECT" --project-directory "$PI" -f "$PI/docker-compose.yml" -f "$PI/docker-compose.override.yml" \
  up -d pihole ci-other 2>&1 | tail -5
deploy 0-first
check "first run records the current commit" '[[ $rc == 0 && "$(applied)" == "$(git -C "$PI" rev-parse HEAD)" ]]'
check "live Pi-hole answers on 127.0.0.1:53 and the LAN IP" dns_both

echo "── (i) a good Pi-hole change"
setcompose 's/FTLCONF_dns_cache_size=10000/FTLCONF_dns_cache_size=15000/'; commit "pihole: cache 15000"
C1=$(G rev-parse HEAD); before=$(cid pihole)
deploy 1-good
check "deploy succeeded and NEW is applied" '[[ $rc == 0 && "$(applied)" == "$C1" ]]'
check "the test ran first and passed" 'grep -q "testing the new definition" "$T/1-good.log" && grep -q "Pi-hole test: PASSED" "$T/1-good.log"'
check "live Pi-hole was recreated" '[[ "$(cid pihole)" != "$before" ]]'
check "it runs the new setting" 'env_of | grep -q "FTLCONF_dns_cache_size=15000"'
check "its definition hash matches NEW" '[[ "$(live_hash)" == "$(git -C "$PI" show "$C1:docker-compose.yml" | phash)" ]]'
check "DNS answers through it (127.0.0.1 and LAN IP)" dns_both
setcompose 's/ci.rev=0/ci.rev=1/'; commit "ci-other only"
before=$(cid pihole)
deploy 1b-unchanged
check "an unchanged Pi-hole is neither retested nor recreated" '[[ $rc == 0 && "$(cid pihole)" == "$before" ]] && ! grep -q "testing the new definition" "$T/1b-unchanged.log"'

echo "── (ii) a broken Pi-hole change"
: > "$T/notify.log"
setcompose 's/FTLCONF_dns_cache_size=15000/FTLCONF_dns_cache_size=notanumber/; s/ci.rev=1/ci.rev=2/'; commit "pihole: broken cache size"
C2=$(G rev-parse HEAD); before=$(cid pihole)
deploy 2-broken
check "deploy finished and still marked NEW applied" '[[ $rc == 0 && "$(applied)" == "$C2" ]]'
check "live Pi-hole NOT recreated (same container)" '[[ "$(cid pihole)" == "$before" ]]'
check "it still runs the old setting and answers DNS" 'env_of | grep -q "FTLCONF_dns_cache_size=15000" && dns_both'
check "the deploy says why (the settings check)" 'grep -q "Pi-hole NOT updated, its test failed: ✘ settings" "$T/2-broken.log"'
check "the owner was told once, with the failed check" '[[ $(notes | grep -c "Pi-hole update not applied") == 1 ]] && notes | grep -q "dns_cache_size=notanumber"'
check "the other service was still updated" '[[ "$(docker inspect -f "{{index .Config.Labels \"ci.rev\"}}" "${PROJECT}-ci-other-1")" == 2 ]]'
check "the rejected definition is recorded" '[[ -s "$T/state/pi-deploy-pihole-rejected" ]]'
deploy 2b-again
check "the next run has nothing to do" '[[ $rc == 0 ]] && grep -q "already up to date" "$T/2b-again.log"'
setcompose 's/ci.rev=2/ci.rev=3/'; commit "ci-other only, pihole still broken"
C3=$(G rev-parse HEAD)
deploy 2c-same-rejected
check "a later change elsewhere doesn't retry the rejected Pi-hole" '[[ $rc == 0 && "$(applied)" == "$C3" && "$(cid pihole)" == "$before" ]] && grep -q "failed before" "$T/2c-same-rejected.log" && ! grep -q "testing the new definition" "$T/2c-same-rejected.log"'
check "no second message about it" '[[ $(notes | grep -c "Pi-hole update not applied") == 1 ]]'

echo "── (iii) DNS fails after the swap"
: > "$T/notify.log"
setcompose "s#FTLCONF_dns_cache_size=notanumber#FTLCONF_dns_cache_size=15000\n      - FTLCONF_dns_blockTTL=3#; /^  pihole:\$/,/^  [^ ]/s#image: $BASE_IMAGE\$#image: $FIXTURE_IMAGE#"
G diff --quiet && die "fixture edit for (iii) didn't apply"
[[ $(grep -c "image: $FIXTURE_IMAGE" "$T/dev/docker-compose.yml") == 1 ]] || die "fixture edit for (iii) must change only pihole's image"
commit "pihole: new image + blockTTL (DNS will fail after the swap)"
C4=$(G rev-parse HEAD); old_img=$(docker inspect -f '{{.Image}}' pihole); before=$(cid pihole)
deploy 3-rollback "$T/bin-baddns"
check "the test passed, then the swap happened" 'grep -q "Pi-hole test: PASSED" "$T/3-rollback.log" && grep -q "DNS doesn.t answer after the swap" "$T/3-rollback.log"'
check "rolled back to the previous definition (from before the rejected one)" '[[ "$(live_hash)" == "$(git -C "$PI" show "$C1:docker-compose.yml" | phash)" ]] && ! env_of | grep -q blockTTL'
check "and to the previous image" '[[ "$(docker inspect -f "{{.Image}}" pihole)" == "$old_img" && "$(cid pihole)" != "$before" ]]'
check "DNS answers again" dns_both
check "NEW is recorded as rejected for Pi-hole" 'grep -q "$(docker image inspect -f "{{.Id}}" "$FIXTURE_IMAGE")" "$T/state/pi-deploy-pihole-rejected"'
check "the owner was told it rolled back" 'notes | grep -q "previous one is back and answering"'
check "the run finished, NEW applied" '[[ $rc == 0 && "$(applied)" == "$C4" ]]'

echo "── (iv) the new Pi-hole passes its test but won't start"
: > "$T/notify.log"; rm -f "$T/state/pi-deploy-last-error"
setcompose '/FTLCONF_dns_blockTTL=3/d; s#FTLCONF_dns_cache_size=15000#FTLCONF_dns_cache_size=16000#'
G diff --quiet && die "fixture edit for (iv) didn't apply"
commit "pihole: cache 16000 (its start fails 3 times)"
C5=$(G rev-parse HEAD); live_before=$(live_hash); rej_before=$(cat "$T/state/pi-deploy-pihole-rejected")
echo 3 > "$T/upfail"
deploy 4-upfail-1 "$T/bin-upfail"
check "the test passed, then the start failed" 'grep -q "Pi-hole test: PASSED" "$T/4-upfail-1.log" && grep -q "couldn.t recreate it" "$T/4-upfail-1.log"'
check "the live Pi-hole is the one from before" '[[ "$(live_hash)" == "$live_before" ]] && dns_both'
check "not rejected: the run fails, NEW not applied" '[[ $rc != 0 && "$(applied)" == "$C4" && "$(cat "$T/state/pi-deploy-pihole-rejected")" == "$rej_before" ]]'
check "the owner was told once that it retries" '[[ $(notes | grep -c "passed its test but wouldn.t start") == 1 ]]'
deploy 4-upfail-2 "$T/bin-upfail"
check "the 2nd run tests and tries again, still not rejected" '[[ $rc != 0 && "$(applied)" == "$C4" && "$(cat "$T/state/pi-deploy-pihole-rejected")" == "$rej_before" ]] && grep -q "couldn.t recreate it" "$T/4-upfail-2.log"'
check "no second message for the same failure" '[[ $(notes | grep -c "passed its test but wouldn.t start") == 1 ]]'
deploy 4-upfail-3 "$T/bin-upfail"
check "the 3rd failed start rejects it and the run finishes" '[[ $rc == 0 && "$(applied)" == "$C5" && "$(cat "$T/state/pi-deploy-pihole-rejected")" != "$rej_before" ]]'
check "the owner was told it won't be tried again" 'notes | grep -q "wouldn.t start, 3 runs in a row"'
check "the live Pi-hole still answers" dns_both

echo "── (v) after a start that failed once, the next run swaps it in"
: > "$T/notify.log"; rm -f "$T/state/pi-deploy-last-error"
setcompose 's#FTLCONF_dns_cache_size=16000#FTLCONF_dns_cache_size=17000#'
commit "pihole: cache 17000 (its start fails once)"
C6=$(G rev-parse HEAD)
echo 1 > "$T/upfail"
deploy 5-upfail-once "$T/bin-upfail"
check "the first try retries" '[[ $rc != 0 && "$(applied)" == "$C5" ]]'
deploy 5-swap "$T/bin-upfail"
check "the next run swaps it in" '[[ $rc == 0 && "$(applied)" == "$C6" ]] && env_of | grep -q FTLCONF_dns_cache_size=17000 && dns_both'
check "the failed-start count is cleared" '[[ ! -e "$T/state/pi-deploy-pihole-upfail" ]]'

echo
if ((FAILS)); then echo "✘ $FAILS check(s) failed (KEEP=1 keeps the logs)"; exit 1; fi
echo "✔ pi-deploy.sh Pi-hole gate: all checks passed"
