#!/usr/bin/env bash
# ==============================================================================
#  hermes/npu-agent/shared-db.sh: the NPU agent and the Pi's kagent-db, one writer at a time
#
#    bash hermes/npu-agent/shared-db.sh check     read-only: kagent logins connected to kagent-db, and
#                                              the schema versions (the Pi's vs this kagent's)
#    bash hermes/npu-agent/shared-db.sh connect   point this kagent at the Pi (hermes/kagent/use-shared-db.sh,
#                                              never --migrate) with the controller held at 0 replicas
#    bash hermes/npu-agent/shared-db.sh test      controller -> 1, one chat through A2A, controller -> 0
#    bash hermes/npu-agent/shared-db.sh stop      controller -> 0
#
#  Runs in WSL on the laptop. The kagent controller is the only part of kagent that talks to the
#  database, so "one writer" = this controller runs only while no other kagent login is connected.
#  The 0 is a Helm value (kagent-values-standby.yaml), not only `kubectl scale`: Helm 3's upgrade
#  would put a hand-scaled controller back to 1 (use-shared-db.sh runs helm upgrade).
#
#  Env: PI_HOST (192.168.1.3)  PI_USER (pi)  KEY (~/.ssh/hermes_pi_ed25519)
#       A2A_PORT (18083, hermes-a2a's port in WSL)
# ==============================================================================
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PI_HOST=${PI_HOST:-192.168.1.3}
PI_USER=${PI_USER:-pi}
KEY=${KEY:-$HOME/.ssh/hermes_pi_ed25519}
A2A_PORT=${A2A_PORT:-18083}
CHART=${KAGENT_CHART:-oci://ghcr.io/kagent-dev/kagent/helm/kagent}
NS=kagent
say() { echo -e "\033[1;36m▸\033[0m $*"; }
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }
for t in kubectl helm python3; do command -v "$t" >/dev/null || die "$t is missing"; done
SSH=(ssh -i "$KEY" -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=8 "$PI_USER@$PI_HOST")
# Only check/connect/test need the Pi; stop must work when the Pi or the network is down.
pi_init() {
  command -v ssh >/dev/null || die "ssh is missing"
  [[ -f "$KEY" && -f "$KEY.added" ]] || die "the Pi doesn't have this laptop's Hermes key yet (hermes/npu-agent/README.md → SSH key)"
  MY_IP=$("${SSH[@]}" 'echo "${SSH_CLIENT%% *}"')   # this laptop as the Pi sees it
  [[ "$MY_IP" =~ ^[0-9.]+$ ]] || die "couldn't tell this laptop's address from the Pi"
}

q_pi() {     # read-only query on the Pi's kagent-db
  "${SSH[@]}" "docker exec -i -e PGOPTIONS=-cclient_min_messages=error kagent-db psql --no-psqlrc -tAq -U kagent -d kagent -F ' '" <<<"$1"
}
q_local() {  # this kagent's own (bundled) database
  kubectl -n "$NS" exec deploy/kagent-postgresql -c postgresql -- env PGOPTIONS=-cclient_min_messages=error psql --no-psqlrc -tAq -U postgres -d kagent -c "$1" 2>/dev/null
}
MIGRATION="SELECT coalesce(max(version_id),0) FROM kagent.schema_migrations WHERE is_applied"

# kagent's logins on kagent-db, as "<address> <login> <connections>" lines
connections() {
  q_pi "SELECT coalesce(host(client_addr),'local'), usename, count(*) FROM pg_stat_activity
        WHERE datname = 'kagent' AND usename IN ('kagent_owner_user','kagent_readwrite_user')
        GROUP BY 1, 2 ORDER BY 1, 2"
}

# guard: refuse unless no other kagent is connected and the schema matches this kagent
guard() {
  local c others v_pi v_here
  c=$(connections)
  echo "   pg_stat_activity, kagent logins (address login connections): ${c:-none}" | sed 's/$/ /'
  others=$(awk -v me="$MY_IP" 'NF && $1 != me' <<<"$c")
  [[ -z "$others" ]] || die "another kagent is connected to kagent-db (the main Hermes?):
$others
   One writer at a time: nothing started. Try again when the main Hermes is off."
  v_pi=$(q_pi "$MIGRATION" 2>/dev/null || echo none)
  v_here=$(q_local "$MIGRATION" 2>/dev/null || echo none)
  echo "   kagent schema migration: Pi $v_pi, this kagent $v_here"
  [[ "$v_pi" == "$v_here" && "$v_pi" != none ]] \
    || die "schema versions differ (Pi $v_pi, here $v_here): this controller would migrate the shared schema. Same kagent version first."
  ok "no other writer connected (this laptop is $MY_IP), schema matches"
}

controller_replicas() { kubectl -n "$NS" get deploy kagent-controller -o jsonpath='{.spec.replicas}'; }
helm_status() { helm -n "$NS" status kagent -o json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["info"]["status"])' 2>/dev/null || true; }
# A first `kagent install` can time out in helm while kagent itself comes up fine: the release stays
# pending-install and helm refuses every upgrade, standby's included. Mark it deployed here, but only
# while this kagent still uses its own database (its running controller then proves the install
# worked and writes nothing to the Pi). Same record rewrite as use-shared-db.sh --fix-pending.
fix_pending() {
  local st sec
  st=$(helm_status)
  [[ "$st" == pending-* ]] || return 0
  if shared_db_on; then
    kubectl -n "$NS" scale deploy/kagent-controller --replicas=0 >/dev/null
    die "helm release kagent is '$st' while this kagent points at the Pi: controller scaled to 0. Fix helm by hand (hermes/npu-agent/README.md)"
  fi
  kubectl -n "$NS" rollout status deployment/kagent-controller --timeout=60s >/dev/null \
    || die "helm release kagent is '$st' and kagent's controller isn't up either: reinstall (install.ps1 -NpuAgent)"
  sec=$(kubectl -n "$NS" get secret -l "owner=helm,name=kagent,status=$st" \
        --sort-by=.metadata.creationTimestamp -o jsonpath='{.items[-1:].metadata.name}')
  [[ -n "$sec" ]] || die "no helm record with status $st for kagent"
  kubectl -n "$NS" get secret "$sec" -o json | python3 -c '
import base64, gzip, json, sys
s = json.load(sys.stdin)
raw = base64.b64decode(base64.b64decode(s["data"]["release"]))
rel = json.loads(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
rel["info"]["status"] = "deployed"
s["data"]["release"] = base64.b64encode(base64.b64encode(gzip.compress(json.dumps(rel).encode()))).decode()
s["metadata"]["labels"]["status"] = "deployed"
for k in ("resourceVersion", "uid", "creationTimestamp", "managedFields"):
    s["metadata"].pop(k, None)
print(json.dumps(s))' | kubectl replace -f - >/dev/null
  ok "helm record $sec: $st → deployed"
}
standby() {   # controller -> 0, also in Helm's values so an upgrade keeps it at 0
  local v
  v=$(helm -n "$NS" get metadata kagent -o json | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')
  helm upgrade kagent "$CHART" --version "$v" -n "$NS" --reuse-values -f "$HERE/kagent-values-standby.yaml" --wait --timeout 10m >/dev/null
  kubectl -n "$NS" scale deploy/kagent-controller --replicas=0 >/dev/null
  kubectl -n "$NS" wait --for=delete pod -l app.kubernetes.io/component=controller --timeout=120s >/dev/null 2>&1 || true
  [[ "$(controller_replicas)" == 0 ]] || die "kagent-controller isn't at 0 replicas: kubectl -n $NS get deploy kagent-controller"
  ok "kagent controller at 0 replicas (standby)"
}
shared_db_on() {
  [[ "$(kubectl -n "$NS" get secret kagent-pi-db-readwrite -o name 2>/dev/null)" != "" ]] &&
    helm -n "$NS" get values kagent -o json | python3 -c 'import json,sys; v=json.load(sys.stdin); print(v["database"]["postgres"]["readWriteConnectionStringSecretRef"]["name"])' 2>/dev/null \
      | grep -qx kagent-pi-db-readwrite
}

case "${1:-}" in
  check)
    pi_init
    c=$(connections); echo "kagent logins on kagent-db (address login connections), this laptop = $MY_IP:"; echo "${c:-  none}"
    echo "schema migration: Pi $(q_pi "$MIGRATION" 2>/dev/null || echo none), this kagent $(q_local "$MIGRATION" 2>/dev/null || echo none)"
    echo "this controller: $(controller_replicas) replicas; database: $(shared_db_on && echo "the Pi's kagent-db" || echo 'its own')"
    ;;
  connect)
    pi_init
    guard
    fix_pending
    say "holding the controller at 0 first, so pointing it at the Pi connects nothing"
    standby
    PI_HOST=$PI_HOST PI_USER=$PI_USER KEY=$KEY bash "$HERE/../kagent/use-shared-db.sh" --fix-pending
    [[ "$(controller_replicas)" == 0 ]] || { kubectl -n "$NS" scale deploy/kagent-controller --replicas=0 >/dev/null; die "the controller came up during the switch: scaled back to 0, check: bash $0 check"; }
    ok "this kagent now uses the Pi's kagent-db; controller at 0. Try it: bash $0 test"
    ;;
  test)
    shared_db_on || die "this kagent isn't pointed at the Pi yet: bash $0 connect"
    pi_init
    guard
    # pg_stat_activity can't lock out the main Hermes, so the check is repeated for as long as this
    # controller runs: a watcher every 5 s scales it back to 0 as soon as another kagent shows up.
    WATCH_PID=""
    trap '[[ -n "$WATCH_PID" ]] && kill "$WATCH_PID" 2>/dev/null; kubectl -n "$NS" scale deploy/kagent-controller --replicas=0 >/dev/null; echo "   controller back to 0 replicas"' EXIT
    others_now() { connections | awk -v me="$MY_IP" 'NF && $1 != me'; }
    [[ -z "$(others_now)" ]] || die "another kagent connected just now: nothing started"
    say "controller -> 1 (connects to the Pi's kagent-db)"
    kubectl -n "$NS" scale deploy/kagent-controller --replicas=1 >/dev/null
    ( while sleep 5; do
        o=$(others_now 2>/dev/null) || continue
        if [[ -n "$o" ]]; then
          kubectl -n "$NS" scale deploy/kagent-controller --replicas=0 >/dev/null
          echo -e "\n\033[0;31m✘\033[0m another kagent connected during the test ($o): controller scaled to 0" >&2
          kill -TERM $$ 2>/dev/null; exit 0
        fi
      done ) &
    WATCH_PID=$!
    kubectl -n "$NS" rollout status deploy/kagent-controller --timeout=600s >/dev/null
    for _ in $(seq 60); do
      [[ "$(kubectl -n "$NS" get agent npu-agent -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')" == True ]] && break; sleep 5
    done
    echo "   connected now: $(connections | tr '\n' ';')"
    say "one chat through A2A (127.0.0.1:$A2A_PORT): \"help\""
    python3 - "$A2A_PORT" <<'PY'
# the same A2A 1.0 calls as the bot (scripts/gsbot/hermes.py): SendMessage, then GetTask until done
import json, sys, time, urllib.request, uuid
url = f"http://127.0.0.1:{sys.argv[1]}/agents/kagent/npu-agent"
def rpc(method, params, timeout=60):
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", "A2A-Version": "1.0"})
    out = json.load(urllib.request.urlopen(req, timeout=timeout))
    if out.get("error"): sys.exit(f"   A2A error: {out['error']}")
    return out.get("result") or {}
for _ in range(30):   # the port-forward reconnects within ~10 s once the controller is up
    try: urllib.request.urlopen(url + "/.well-known/agent-card.json", timeout=5); break
    except Exception: time.sleep(5)
t0 = time.time()
task = rpc("SendMessage", {"message": {"messageId": uuid.uuid4().hex, "role": "ROLE_USER", "parts": [{"text": "help"}]},
                           "configuration": {"blocking": False}})
task = task.get("task", task)
while str((task.get("status") or {}).get("state", "")).lower().replace("task_state_", "") in ("submitted", "working", ""):
    if time.time() - t0 > 600: sys.exit("   no answer in 10 min")
    time.sleep(3); task = rpc("GetTask", {"id": task["id"]}, 30)
texts = [p.get("text", "") for a in task.get("artifacts") or [] for p in a.get("parts") or []]
print(f"   state {task['status'].get('state')} after {time.time() - t0:.0f} s; reply: {' '.join(texts)[:500]!r}")
PY
    ;;
  stop)   # local only: works with the Pi or the network down
    kubectl -n "$NS" scale deploy/kagent-controller --replicas=0 >/dev/null
    ok "kagent controller scaled to 0"
    if [[ "$(helm_status)" == deployed ]]; then
      ( standby ) || echo "   (couldn't also set controller.replicas=0 in Helm, e.g. offline: run stop again later)"
    fi ;;
  *) sed -n '3,12p' "$0"; exit 2 ;;
esac
