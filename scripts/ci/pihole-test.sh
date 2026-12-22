#!/usr/bin/env bash
# ==============================================================================
#  pihole-test.sh: start a Pi-hole definition as a throwaway container on spare
#  ports and check that it really works. The live `pihole` container is never touched.
#
#  The one Pi-hole test, used by:
#   - scripts/pi-deploy.sh, before it swaps the live Pi-hole (a failure keeps the old one)
#   - the Pi's runner (.github/workflows/pihole-pi-test.yml), through the root-owned
#     pihole-ci-test@.service that scripts/ci/install-pi-runner.sh installs (--request)
#
#  Usage:
#    bash scripts/ci/pihole-test.sh                       the repo's docker-compose.yml (+ its override)
#    bash scripts/ci/pihole-test.sh --compose FILE [--compose OVERRIDE] [--project-directory DIR]
#    pihole-test.sh --request FILE      IMAGE= and FTLCONF_*= lines, strictly checked (runner)
#    pihole-test.sh --query SERVER PORT NAME [tcp]   one A lookup, prints rcode + addresses
#    pihole-test.sh --rev-servers VALUE   which routers the local-domain check would ask (testing aid)
#
#  Env: PIHOLE_TEST_UPSTREAM=0   skip the outside lookup (no internet); it says so
#       PIHOLE_TEST_DNS_PORT     host port for its DNS, on 127.0.0.1 only (15353)
#       PIHOLE_TEST_TIMEOUT      seconds it may take to answer (180; FTL can take 30-90 s on a Pi)
#       PIHOLE_TEST_SETTLE       seconds it must then stay up without a restart (20)
#       PIHOLE_TEST_NAME         outside name to look up (cloudflare.com)
#       PIHOLE_TEST_DNSSEC_BAD   a name with a deliberately broken DNSSEC signature (dnssec-failed.org):
#                                with DNSSEC on it must fail (SERVFAIL), never resolve
#  Local domain: for each enabled dns.revServers entry (e.g. true,192.168.1.0/24,192.168.1.1,home),
#  pihole-ci-test.<domain> must get an answer through the test Pi-hole (NOERROR or NXDOMAIN, not
#  SERVFAIL). Only private/link-local router addresses are asked, and the router is asked directly
#  first: if it doesn't answer itself, the check is skipped, so a router hiccup never fails a test.
#  Exit: 0 every check passed · 1 a check failed · 3 only the outside lookup failed · 2 couldn't test
# ==============================================================================
set -euo pipefail

PORT="${PIHOLE_TEST_DNS_PORT:-15353}"
TIMEOUT="${PIHOLE_TEST_TIMEOUT:-180}"
SETTLE="${PIHOLE_TEST_SETTLE:-20}"
UPSTREAM="${PIHOLE_TEST_UPSTREAM:-1}"
EXT_NAME="${PIHOLE_TEST_NAME:-cloudflare.com}"
BLOCKED_NAME="blocked.pihole-ci-test.example.com"
BAD_NAME="${PIHOLE_TEST_DNSSEC_BAD:-dnssec-failed.org}"
MEM_DEFAULT=268435456             # 256m, the live container's mem_limit
LOCK=/run/lock/pihole-ci-test.lock; [[ -d /run/lock ]] || LOCK=/tmp/pihole-ci-test.lock
for v in PORT TIMEOUT SETTLE; do [[ "${!v}" =~ ^[0-9]+$ ]] || { echo "✘ $v must be a number"; exit 2; }; done

# One DNS lookup (A, IN) without dig: prints "rcode=<NAME>" then one address per line.
dnsq() {
  python3 -I - "$@" <<'PY'
import random, socket, struct, sys
server, port, name = sys.argv[1], int(sys.argv[2]), sys.argv[3]
tcp = len(sys.argv) > 4 and sys.argv[4] == "tcp"
qid = random.randrange(65536)
q = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
for label in name.rstrip(".").split("."):
    q += bytes([len(label)]) + label.encode("ascii")
q += b"\0" + struct.pack(">HH", 1, 1)
fam = socket.AF_INET6 if ":" in server else socket.AF_INET
try:
    if tcp:
        s = socket.socket(fam, socket.SOCK_STREAM); s.settimeout(3); s.connect((server, port))
        s.sendall(struct.pack(">H", len(q)) + q)
        buf = b""
        while len(buf) < 2 or len(buf) < 2 + struct.unpack(">H", buf[:2])[0]:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        data = buf[2:]
    else:
        s = socket.socket(fam, socket.SOCK_DGRAM); s.settimeout(3); s.sendto(q, (server, port))
        data = s.recv(4096)
except OSError:
    sys.exit(1)
if len(data) < 12 or struct.unpack(">H", data[:2])[0] != qid:
    sys.exit(1)
flags, qd, an = struct.unpack(">HHH", data[2:8])
def skip(off):
    while True:
        n = data[off]
        if n == 0: return off + 1
        if n & 0xC0 == 0xC0: return off + 2
        off += n + 1
off = 12
for _ in range(qd): off = skip(off) + 4
print("rcode=" + {0: "NOERROR", 2: "SERVFAIL", 3: "NXDOMAIN", 5: "REFUSED"}.get(flags & 0xF, str(flags & 0xF)))
for _ in range(an):
    off = skip(off)
    typ, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[off:off + 10]); off += 10
    if typ == 1 and rdlen == 4:
        print(socket.inet_ntoa(data[off:off + 4]))
    off += rdlen
PY
}

if [[ "${1:-}" == --query ]]; then
  [[ $# -ge 4 ]] || { echo "usage: $0 --query SERVER PORT NAME [tcp]"; exit 2; }
  shift; dnsq "$@"; exit
fi

# dns.revServers (as FTL prints it, a [ ... ] list, or one raw entry) → "server port domain" per
# enabled entry whose server is a private or link-local IP and whose domain is a plain name.
# The value can come from a PR and this runs as root: nothing else is ever asked.
rev_servers() {
  python3 -I - "$1" <<'PY'
import ipaddress, re, sys
raw = sys.argv[1].strip()
if raw.startswith("[") and raw.endswith("]"):
    raw = raw[1:-1]
# FTL lists entries ", "-separated; one entry is enabled,cidr,server[#port],domain
entries = re.split(r"\s*;\s*|,\s+|\n", raw)
for e in entries:
    parts = [x.strip().strip('"') for x in e.split(",")]
    if len(parts) != 4 or parts[0].lower() != "true" or not parts[3]:
        continue
    server, _, port = parts[2].partition("#")
    try:
        ip = ipaddress.ip_address(server.strip("[]"))
        port = int(port or 53)
    except ValueError:
        print(f"# {parts[2]}: not an IP address", file=sys.stderr); continue
    if not (ip.is_private or ip.is_link_local) or ip.is_loopback or ip.is_unspecified or not 0 < port < 65536:
        print(f"# {parts[2]}: not a private LAN address, never asked", file=sys.stderr); continue
    dom = parts[3].rstrip(".")
    if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]{0,62})(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}))*", dom) or len(dom) > 200:
        print(f"# {parts[3]}: not a plain domain name", file=sys.stderr); continue
    print(ip, port, dom)
PY
}

if [[ "${1:-}" == --rev-servers ]]; then
  [[ $# -eq 2 ]] || { echo "usage: $0 --rev-servers VALUE"; exit 2; }
  rev_servers "$2"; exit
fi

COMPOSE_FILES=(); PROJECT_DIR=""; REQUEST=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --compose) COMPOSE_FILES+=("$2"); shift 2 ;;
    --project-directory) PROJECT_DIR="$2"; shift 2 ;;
    --request) REQUEST="$2"; shift 2 ;;
    -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
    *) echo "unknown option: $1"; exit 2 ;;
  esac
done

FAILED=(); PASSED=0
ok()   { echo "✔ $1: $2"; PASSED=$((PASSED + 1)); }
bad()  { echo "✘ $1: $2"; FAILED+=("$1"); }
skip() { echo "– $1: skipped, $2"; }
finish() {
  if ((${#FAILED[@]} == 0)); then echo "Pi-hole test: PASSED ($PASSED checks)"; exit 0; fi
  echo "Pi-hole test: FAILED: ${FAILED[*]}"
  [[ "${FAILED[*]}" == "upstream" ]] && exit 3
  exit 1
}

# ── the definition to test: image + environment (+ memory limit), NUL-separated KEY=VALUE
if [[ -n "$REQUEST" ]]; then
  # From the runner's spool: read without following links, then checked line by line. Errors
  # name the line only, never its text (the result log is readable by the runner).
  DEF=$(python3 -I - "$REQUEST" <<'PY' | tr '\n' '\0' | base64 -w0
import os, re, stat, sys
try:
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except OSError as e:
    sys.exit(f"ERR can't open the request ({e.strerror})")
st = os.fstat(fd)
if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
    sys.exit("ERR the request isn't a plain file")
if st.st_size > 16384:
    sys.exit("ERR the request is larger than 16 KiB")
raw = os.read(fd, 16385); os.close(fd)
if b"\0" in raw or b"\r" in raw:
    sys.exit("ERR the request holds NUL or CR bytes")
try:
    text = raw.decode("utf-8")
except UnicodeDecodeError:
    sys.exit("ERR the request isn't UTF-8")
image, env, seen = None, [], set()
RUNNER_SKIP = re.compile(r"FTLCONF_(misc_dnsmasq_lines|misc_etc_dnsmasq_d|files_[A-Za-z0-9_]+)", re.I)
for n, line in enumerate(text.split("\n"), 1):
    if not line or line.startswith("#"):
        continue
    k, eq, v = line.partition("=")
    if not eq or k in seen:
        sys.exit(f"ERR line {n}: not KEY=VALUE, or a repeated key")
    seen.add(k)
    if k == "IMAGE":
        if not re.fullmatch(r"pihole/pihole:[0-9]{4}\.[0-9]{2}\.[0-9]+", v):
            sys.exit(f"ERR line {n}: IMAGE must be pihole/pihole:<YYYY.MM.N>")
        image = v
    elif re.fullmatch(r"FTLCONF_[A-Za-z0-9_]+", k) and len(k) <= 80:
        if len(v) > 512 or any(ord(c) < 32 or ord(c) == 127 for c in v):
            sys.exit(f"ERR line {n}: value too long or not a single printable line")
        # settings that make FTL/dnsmasq load files or run scripts (dhcp-script, conf-file, ...)
        # never come from the runner: pi-deploy.sh tests them, from main, before the swap
        if RUNNER_SKIP.fullmatch(k):
            print(f"– line {n}: {k} skipped on the runner (it can load files or run commands); "
                  "scripts/pi-deploy.sh tests it before the swap", file=sys.stderr)
            continue
        env.append(f"{k}={v}")
    else:
        sys.exit(f"ERR line {n}: only IMAGE and FTLCONF_* keys are allowed")
if image is None or len(env) > 64:
    sys.exit("ERR the request needs one IMAGE line and at most 64 FTLCONF_* lines")
print(f"IMAGE={image}")
print("MEM=268435456")
for e in env:
    print(e)
PY
) || { bad request "rejected (see the line above)"; finish; }
else
  ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
  if ((${#COMPOSE_FILES[@]} == 0)); then
    COMPOSE_FILES=("$ROOT/docker-compose.yml")
    [[ -f "$ROOT/docker-compose.override.yml" ]] && COMPOSE_FILES+=("$ROOT/docker-compose.override.yml")
  fi
  cargs=(); for f in "${COMPOSE_FILES[@]}"; do cargs+=(-f "$f"); done
  [[ -n "$PROJECT_DIR" ]] && cargs+=(--project-directory "$PROJECT_DIR")
  # every profile, env files unresolved: only the pihole service is rendered
  json=$(docker compose "${cargs[@]}" --profile '*' config --no-env-resolution --format json pihole 2>&1) \
    || { echo "✘ compose: can't render the pihole service: $(tail -c 400 <<<"$json")"; exit 2; }
  DEF=$(python3 -I -c '
import json, sys
s = json.load(sys.stdin)["services"]["pihole"]
print("IMAGE=" + s["image"])
print("MEM=" + str(s.get("mem_limit") or 268435456))
for k, v in (s.get("environment") or {}).items():
    if v is not None and (k.startswith("FTLCONF_") or k == "TZ"):
        print(f"{k}={v}")' <<<"$json" | tr '\n' '\0' | base64 -w0) \
    || { echo "✘ compose: the rendered pihole service has no image"; exit 2; }
fi
IMAGE=""; MEM=$MEM_DEFAULT; ENVS=()
while IFS= read -r -d '' kv; do
  case "$kv" in
    IMAGE=*) IMAGE=${kv#IMAGE=} ;;
    MEM=*) MEM=${kv#MEM=} ;;
    *) ENVS+=("$kv") ;;
  esac
done < <(base64 -d <<<"$DEF")
[[ "$MEM" =~ ^[0-9]+$ ]] || MEM=$MEM_DEFAULT
echo "Pi-hole test of $IMAGE (${#ENVS[@]} settings) on 127.0.0.1:$PORT"

# ── image: pinned to a version, and it exists
tag=${IMAGE%%@*}; tag=${tag##*/}
if [[ "$tag" == *:* ]]; then tag=${tag##*:}; else tag=""; fi
if [[ "$tag" =~ ^v?[0-9]+(\.[0-9]+)+$ ]]; then ok image-pinned "$IMAGE"
else bad image-pinned "$IMAGE has no version tag (use e.g. pihole/pihole:2026.11.0, never :latest)"; fi
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  if ! out=$(docker pull -q "$IMAGE" 2>&1); then
    if grep -qiE 'not found|manifest unknown|does not exist|repository .* not' <<<"$out"; then
      bad image-exists "$IMAGE doesn't exist on the registry"; finish
    fi
    echo "✘ couldn't pull $IMAGE (registry or network problem): $(tail -c 300 <<<"$out")"; exit 2
  fi
fi
ok image-exists "$IMAGE"

# ── one test at a time on this machine (deploy and runner share the port)
exec 9>>"$LOCK" 2>/dev/null || exec 9<"$LOCK" 2>/dev/null || { echo "✘ can't open $LOCK"; exit 2; }
flock -w 900 9 || { echo "✘ another Pi-hole test is still running"; exit 2; }
for c in $(docker ps -aq --filter label=pihole-ci-test=1); do docker rm -fv "$c" >/dev/null 2>&1 || true; done

NAME="pihole-ci-test-$$"
# shellcheck disable=SC2329  # run by the trap below
cleanup() { docker rm -fv "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT
trap 'exit 2' INT TERM
run=(docker run -d --name "$NAME" --label pihole-ci-test=1 --restart no
     -p "127.0.0.1:$PORT:53/udp" -p "127.0.0.1:$PORT:53/tcp"
     --memory "$MEM" --pids-limit 512 -v /etc/pihole)
for e in "${ENVS[@]}"; do run+=("--env=$e"); done
if ! out=$("${run[@]}" "$IMAGE" 2>&1); then
  echo "✘ couldn't start a test container (port $PORT busy?): $(tail -c 300 <<<"$out")"; exit 2
fi

# ── starts: answers pi.hole on the spare port within the timeout
state() { docker inspect -f '{{.State.Status}} {{.State.StartedAt}} {{.RestartCount}}' "$NAME" 2>/dev/null || echo gone; }
t0=$SECONDS; up=0
while ((SECONDS - t0 < TIMEOUT)); do
  [[ "$(state)" == running* ]] || break
  if dnsq 127.0.0.1 "$PORT" pi.hole 2>/dev/null | grep -qE '^[0-9]+\.'; then up=1; break; fi
  sleep 3
done
if ((up == 0)); then
  bad starts "no DNS answer within ${TIMEOUT}s (state: $(state | cut -d' ' -f1))"
  docker logs --tail 15 "$NAME" 2>&1 | sed 's/^/    /'
  finish
fi
ok starts "answered after $((SECONDS - t0))s"
first=$(state)

# ── settings: every FTLCONF_* reads back the same through pihole-FTL --config <key>
#    (FTL maps FTLCONF_a_b_c to a.b.c case-insensitively; list values are ;-separated)
if ! python3 -I - "$NAME" "${ENVS[@]}" <<'PY'
import subprocess, sys
name, pairs = sys.argv[1], sys.argv[2:]
def ftl(*a):
    r = subprocess.run(["docker", "exec", name, "pihole-FTL", "--config", *a],
                       capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout.strip()
rc, listing = ftl()
keys = {}
for line in listing.splitlines():
    k = line.split(" = ", 1)[0].strip()
    if k:
        keys[k.replace(".", "_").lower()] = k
bad = 0
for kv in pairs:
    env, _, want = kv.partition("=")
    if not env.startswith("FTLCONF_"):
        continue
    key = keys.get(env[8:].lower())
    if key is None:
        print(f"✘ settings: {env}: FTL has no such setting"); bad += 1; continue
    rc, got = ftl(key)
    # write-only settings: FTL reads them back as ********, so never compare or print them
    if any(w in key.lower() for w in ("password", "pwhash", "totp_secret")) or got == "********":
        print(f"✔ settings: {key} is set (not compared)"); continue
    if got.startswith("[") and got.endswith("]"):
        same = [x.strip() for x in got[1:-1].split(", ") if x.strip()] == [x.strip() for x in want.split(";") if x.strip()]
    else:
        same = got == want or got.casefold() == want.casefold()
    if rc == 0 and same:
        print(f"✔ settings: {key} = {got}")
    else:
        print(f"✘ settings: {env}={want} but FTL uses {key} = {got or '?'}"); bad += 1
sys.exit(1 if bad else 0)
PY
then FAILED+=(settings); else PASSED=$((PASSED + 1)); fi

# ── admin page answers (inside the container, on the port FTL reads back)
wport=$(docker exec "$NAME" pihole-FTL --config webserver.port 2>/dev/null | grep -oE '^[0-9]+' || true)
code=$(docker exec "$NAME" curl -s -o /dev/null -m 10 -w '%{http_code}' "http://127.0.0.1:${wport:-80}/admin/" 2>/dev/null || true)
if [[ "$code" =~ ^[23][0-9][0-9]$ ]]; then ok admin "HTTP $code on port ${wport:-80}"
else bad admin "no answer on port ${wport:-80} (HTTP ${code:-none})"; fi

# ── local lookup over UDP and TCP
u=$(dnsq 127.0.0.1 "$PORT" pi.hole 2>/dev/null | grep -E '^[0-9]+\.' | head -1 || true)
t=$(dnsq 127.0.0.1 "$PORT" pi.hole tcp 2>/dev/null | grep -E '^[0-9]+\.' | head -1 || true)
if [[ -n "$u" && -n "$t" ]]; then ok local-lookup "pi.hole → $u (UDP and TCP)"
else bad local-lookup "pi.hole: UDP ${u:-no answer}, TCP ${t:-no answer}"; fi

# ── local domain: names under the router's domain (dns.revServers) still get an answer through
#    Pi-hole, e.g. DNSSEC must not break .home (see the comment in docker-compose.yml)
revs=$(docker exec "$NAME" pihole-FTL --config dns.revServers 2>/dev/null || true)
mapfile -t targets < <(rev_servers "$revs" 2>/dev/null)
if [[ -z "$revs" || "$revs" == "[]" ]]; then
  skip local-domain "no dns.revServers set"
elif ((${#targets[@]} == 0)); then
  skip local-domain "no enabled dns.revServers entry with a private router address and a domain"
else
  for tgt in "${targets[@]}"; do
    read -r rip rport rdom <<<"$tgt"
    q="pihole-ci-test.$rdom"
    direct=$(dnsq "$rip" "$rport" "$q" 2>/dev/null | sed -n 's/^rcode=//p' || true)
    if [[ -z "$direct" || "$direct" == SERVFAIL || "$direct" == REFUSED ]]; then
      skip local-domain "the router $rip didn't answer $q itself (${direct:-no answer}), can't tell"
      continue
    fi
    got=""
    for _ in 1 2 3; do
      got=$(dnsq 127.0.0.1 "$PORT" "$q" 2>/dev/null | sed -n 's/^rcode=//p' || true)
      [[ "$got" == NOERROR || "$got" == NXDOMAIN ]] && break
      sleep 2
    done
    if [[ "$got" == NOERROR || "$got" == NXDOMAIN ]]; then
      ok local-domain "$q → $got through the router $rip (the router says $direct)"
    else
      bad local-domain "$q → ${got:-no answer} through Pi-hole, but the router $rip answers $direct itself"
    fi
  done
fi

# ── blocking: a denied name gets the blocked reply of FTL's dns.blocking.mode
#    (NULL, the default: 0.0.0.0; NXDOMAIN; NODATA: no address; IP modes: some address)
mode=$(docker exec "$NAME" pihole-FTL --config dns.blocking.mode 2>/dev/null || true)
case "$mode" in
  NULL) want='^0\.0\.0\.0$' ;;
  NXDOMAIN) want='^rcode=NXDOMAIN$' ;;
  NODATA) want='^rcode=NOERROR$' ;;
  *) want='^[0-9]+\.' ;;
esac
blocked=""; ans=""
if docker exec "$NAME" pihole deny "$BLOCKED_NAME" >/dev/null 2>&1; then
  for _ in 1 2 3 4 5 6; do          # FTL reloads its lists in the background
    sleep 2
    ans=$(dnsq 127.0.0.1 "$PORT" "$BLOCKED_NAME" 2>/dev/null || true)
    if grep -qE "$want" <<<"$ans" && { [[ "$mode" != NODATA ]] || ! grep -qE '^[0-9]+\.' <<<"$ans"; }; then
      blocked=$(tr '\n' ' ' <<<"$ans"); break
    fi
  done
  if [[ -n "$blocked" ]]; then ok blocking "$BLOCKED_NAME → ${blocked% } (mode ${mode:-?})"
  else bad blocking "$BLOCKED_NAME was not blocked (mode ${mode:-?}, got: $(tr '\n' ' ' <<<"${ans:-no answer}"))"; fi
else
  bad blocking "pihole deny failed inside the container"
fi

# ── outside lookup through its upstreams
if [[ "$UPSTREAM" == 0 ]]; then
  skip upstream "PIHOLE_TEST_UPSTREAM=0 (no outside lookup of $EXT_NAME)"
else
  ext=""
  for _ in 1 2 3 4 5; do
    ext=$(dnsq 127.0.0.1 "$PORT" "$EXT_NAME" 2>/dev/null | grep -E '^[0-9]+\.' | grep -v '^0\.0\.0\.0$' | head -1 || true)
    [[ -n "$ext" ]] && break; sleep 3
  done
  if [[ -n "$ext" ]]; then ok upstream "$EXT_NAME → $ext"
  else bad upstream "$EXT_NAME didn't resolve through the upstreams"; fi
fi

# ── DNSSEC: with dns.dnssec on, a name whose signature is deliberately broken must not resolve.
#    Only a name that resolves fails it; any doubt (no upstream, no answer, the test name gone) skips.
dnssec=$(docker exec "$NAME" pihole-FTL --config dns.dnssec 2>/dev/null || true)
if [[ "$dnssec" != true ]]; then
  skip dnssec "dns.dnssec is ${dnssec:-unreadable}, not true"
elif [[ "$UPSTREAM" == 0 || -z "${ext:-}" ]]; then
  skip dnssec "needs a working outside lookup"
else
  r=""
  for _ in 1 2 3; do
    r=$(dnsq 127.0.0.1 "$PORT" "$BAD_NAME" 2>/dev/null || true)
    grep -qE '^rcode=(SERVFAIL|NOERROR)$' <<<"$r" && break
    sleep 2
  done
  rcode=$(sed -n 's/^rcode=//p' <<<"$r")
  addrs=$(grep -E '^[0-9]+\.' <<<"$r" | paste -sd' ' || true)
  if [[ "$rcode" == SERVFAIL ]]; then ok dnssec "$BAD_NAME → SERVFAIL (its bad signature is refused)"
  elif [[ "$rcode" == NOERROR && -n "$addrs" ]]; then
    bad dnssec "$BAD_NAME resolved ($addrs): DNSSEC is on but answers aren't validated"
  else skip dnssec "$BAD_NAME → ${rcode:-no answer}, can't tell"; fi
fi

# ── stays up: same start, no restarts, still running after the settle period
sleep "$SETTLE"
now=$(state)
if [[ "$now" == running* && "$now" == "$first" ]]; then ok stays-up "running, no restart over ${SETTLE}s"
else bad stays-up "state changed: $first → $now"; docker logs --tail 15 "$NAME" 2>&1 | sed 's/^/    /'; fi

finish
