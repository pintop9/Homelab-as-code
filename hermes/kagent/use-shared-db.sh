#!/usr/bin/env bash
# ==============================================================================
#  use-shared-db.sh: Hermes's memory on the Pi (kagent 1.0 + kagent-db with pgvector)
#
#    bash hermes/kagent/use-shared-db.sh          this PC's kagent → the Pi's kagent-db
#    bash hermes/kagent/use-shared-db.sh --undo   back to this PC's bundled database
#    ... --migrate       then REPLACE the Pi's memory with this OS's (bundled DB): backup on
#                        the Pi first, asks for "yes" (--yes skips the question).
#                        Pop!_OS only: it refuses inside WSL, so Windows' older chats never
#                        overwrite the shared memory (see "Windows' older chats" below)
#    ... --fix-pending   first mark a release stuck in pending-install/-upgrade as deployed
#                        (the kagent CLI's install can time out during the first golden build
#                        while kagent itself comes up fine; helm then refuses every upgrade)
#
#  Run it on each OS of the PC (Pop!_OS, and inside WSL on Windows; wsl/setup.sh runs it for
#  you). Both then share one memory: chats, tasks, sessions and long-term memory. Safe to re-run.
#
#  1. over SSH (Hermes's key), runs kagentdb/setup-kagent.sh on the Pi: kagent's roles, logins,
#     schema and pgvector. Then reads the two logins' passwords from kagentdb/logins.env there.
#  2. Secrets kagent-pi-db-owner / kagent-pi-db-readwrite (namespace kagent) with the
#     connection strings. Passwords go through stdin only: never on screen, argv or in git.
#  3. helm upgrade kagent --reuse-values -f kagent-values-shared-db.yaml, restarts the controller,
#     and checks that kagent's tables now exist on the Pi.
#  This OS's earlier chats stay in its bundled database; --undo shows them again, --migrate
#  copies them over the Pi's. A merge of two systems' memories isn't possible: kagent numbers
#  task events per database, so both start at 1 and one side's events would be dropped.
#  So only Pop!_OS's history is migrated, once.
#
#  Windows' older chats (from before the switch) stay in WSL's bundled database. To see them:
#    bash hermes/kagent/use-shared-db.sh --undo   Hermes on Windows shows its own old chats
#                                                 (new chats then go there too, not to the Pi)
#    bash hermes/kagent/use-shared-db.sh          back to the shared memory on the Pi
#  or read them without switching: kubectl -n kagent exec deploy/kagent-postgresql -c postgresql
#    -- psql -U postgres -d kagent -c 'SELECT * FROM kagent.session'
#
#  Env: PI_HOST (192.168.1.3)  PI_USER (pi)  KEY (~/.ssh/hermes_pi_ed25519)
#       KAGENT_CHART (oci://ghcr.io/kagent-dev/kagent/helm/kagent)
# ==============================================================================
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
PI_HOST=${PI_HOST:-192.168.1.3}
PI_USER=${PI_USER:-pi}
KEY=${KEY:-$HOME/.ssh/hermes_pi_ed25519}
CHART=${KAGENT_CHART:-oci://ghcr.io/kagent-dev/kagent/helm/kagent}
NS=kagent
say() { echo -e "\033[1;36m▸\033[0m $*"; }
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }
UNDO=false FIX_PENDING=false MIGRATE=false YES=false
for a in "$@"; do case "$a" in
  --undo) UNDO=true ;; --fix-pending) FIX_PENDING=true ;; --migrate) MIGRATE=true ;; --yes) YES=true ;;
  *) die "unknown option $a" ;; esac; done
# Only Pop!_OS's history is migrated: Windows' older chats must not replace the shared memory
if $MIGRATE && { [[ -n "${WSL_DISTRO_NAME:-}" ]] || grep -qi microsoft /proc/version 2>/dev/null; }; then
  die "--migrate is for Pop!_OS only (this is WSL): it would replace the shared memory with Windows' older chats. They stay here; to see them: bash hermes/kagent/use-shared-db.sh --undo (then without --undo to come back)"
fi

for t in kubectl helm ssh python3; do command -v "$t" >/dev/null || die "$t is missing"; done
helm -n "$NS" status kagent >/dev/null 2>&1 || die "no helm release 'kagent' in namespace $NS (is kagent installed here?)"
# helm get metadata works whatever the release's status; helm list hides pending ones
VERSION=$(helm -n "$NS" get metadata kagent -o json 2>/dev/null \
  | python3 -c 'import json,sys; print(json.load(sys.stdin).get("version",""))' 2>/dev/null || true)
[[ -n "$VERSION" ]] || VERSION=$(helm -n "$NS" history kagent -o json 2>/dev/null \
  | python3 -c 'import json,sys; h=json.load(sys.stdin); print(h[-1]["chart"].removeprefix("kagent-") if h else "")' 2>/dev/null || true)
[[ -n "$VERSION" ]] || die "can't tell which kagent chart version is installed (helm -n $NS history kagent)"
STATUS=$(helm -n "$NS" status kagent -o json 2>/dev/null \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["info"]["status"])' 2>/dev/null || true)
mark_deployed() {   # rewrite the newest release record's status (helm's storage: base64(gzip(json)) in a Secret)
  local sec
  sec=$(kubectl -n "$NS" get secret -l "owner=helm,name=kagent,status=$STATUS" \
        --sort-by=.metadata.creationTimestamp -o jsonpath='{.items[-1:].metadata.name}')
  [[ -n "$sec" ]] || die "no helm record with status $STATUS for kagent"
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
  ok "helm record $sec: $STATUS → deployed"
  STATUS=deployed
}
case "$STATUS" in
  deployed) ;;
  "") die "can't read the status of helm release kagent (helm -n $NS status kagent)" ;;
  pending-*)
    if $FIX_PENDING; then
      kubectl -n "$NS" rollout status deployment/kagent-controller --timeout=60s >/dev/null \
        || die "kagent's controller isn't up either: not marking the release deployed"
      mark_deployed
    else
      die "helm release kagent is '$STATUS': its install or upgrade never finished in helm, so helm refuses changes. If kagent works (kubectl -n $NS get agent hermes), run again with --fix-pending"
    fi ;;
  *) echo "   (helm release kagent is '$STATUS'; the upgrade below replaces it)" ;;
esac

upgrade() {   # upgrade <values file>: same chart version, keep every other value
  say "kagent $VERSION → $1"
  helm upgrade kagent "$CHART" --version "$VERSION" -n "$NS" --reuse-values -f "$1" \
    --wait --timeout 10m >/dev/null
  kubectl -n "$NS" rollout restart deployment/kagent-controller >/dev/null   # Secrets are read at start
  kubectl -n "$NS" rollout status deployment/kagent-controller --timeout=600s >/dev/null \
    || die "the controller didn't come up: kubectl -n $NS logs deploy/kagent-controller --tail=50"
}

if $UNDO; then
  upgrade kagent-values-local-db.yaml
  ok "this PC's kagent uses its own bundled database again (the Pi's data is kept)"
  exit 0
fi

# ------------------------------------------------------------------ 1) the Pi
[[ -f "$KEY" ]] || die "no SSH key $KEY (Hermes's key for the Pi; the installers make it)"
SSH=(ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=8 "$PI_USER@$PI_HOST")
say "the Pi ($PI_USER@$PI_HOST): kagent-db"
"${SSH[@]}" true 2>/dev/null || die "can't SSH to $PI_USER@$PI_HOST with $KEY"
PI_REPO=$("${SSH[@]}" "docker inspect -f '{{ index .Config.Labels \"com.docker.compose.project.working_dir\" }}' kagent-db 2>/dev/null" || true)
[[ -n "$PI_REPO" ]] || die "kagent-db isn't running on the Pi: there, ./install.sh and tick ai-memory (README → Hermes memory)"
"${SSH[@]}" "test -f '$PI_REPO/kagentdb/setup-kagent.sh'" \
  || die "the Pi's checkout ($PI_REPO) doesn't have kagentdb/setup-kagent.sh yet: it pulls main every 5 min after a merge"
"${SSH[@]}" "bash '$PI_REPO/kagentdb/setup-kagent.sh'"
LOGINS=$("${SSH[@]}" "cat '$PI_REPO/kagentdb/logins.env'")
OWNER_PW=$(sed -n 's/^KAGENT_OWNER_PASSWORD=//p' <<<"$LOGINS" | tail -1)
RW_PW=$(sed -n 's/^KAGENT_READWRITE_PASSWORD=//p' <<<"$LOGINS" | tail -1)
unset LOGINS
[[ "$OWNER_PW" =~ ^[0-9a-f]{32,}$ && "$RW_PW" =~ ^[0-9a-f]{32,}$ ]] || die "couldn't read the logins from the Pi"
timeout 5 bash -c "</dev/tcp/$PI_HOST/5432" 2>/dev/null || die "port 5432 on $PI_HOST doesn't answer from this PC"

# ------------------------------------------------------------------ 2) Secrets
say "Secrets kagent-pi-db-owner / kagent-pi-db-readwrite"
secret() {   # secret <name> <key> <user> <password>: the URL is built and sent through stdin
  printf 'postgres://%s:%s@%s:5432/kagent?sslmode=disable' "$3" "$4" "$PI_HOST" \
    | kubectl -n "$NS" create secret generic "$1" --from-file="$2"=/dev/stdin --dry-run=client -o yaml \
    | kubectl apply -f - >/dev/null
}
secret kagent-pi-db-owner ownerConnectionString kagent_owner_user "$OWNER_PW"
secret kagent-pi-db-readwrite readWriteConnectionString kagent_readwrite_user "$RW_PW"
unset OWNER_PW RW_PW

# ------------------------------------------------------------------ 3) kagent → the Pi
upgrade kagent-values-shared-db.yaml
tables=$("${SSH[@]}" "docker exec kagent-db psql --no-psqlrc -tAq -U kagent -d kagent -c \"SELECT count(*) FROM information_schema.tables WHERE table_schema = 'kagent'\"")
[[ "$tables" =~ ^[0-9]+$ && "$tables" -gt 0 ]] \
  || die "the controller is up, but there are no kagent tables on the Pi: kubectl -n $NS logs deploy/kagent-controller --tail=50"
ok "Hermes's memory is on the Pi now: $tables kagent tables in kagent-db (pgvector on)"

# ------------------------------------------------------------------ 4) --migrate
if $MIGRATE; then
  SRC=(kubectl -n "$NS" exec -i deploy/kagent-postgresql -c postgresql --)
  DST="docker exec -i kagent-db psql --no-psqlrc -v ON_ERROR_STOP=1 -q -U kagent -d kagent"
  "${SRC[@]}" true >/dev/null 2>&1 || die "no bundled database (deploy/kagent-postgresql) here to copy from"
  q_src() { "${SRC[@]}" psql --no-psqlrc -tAq -U postgres -d kagent -c "$1"; }
  q_dst() { "${SSH[@]}" "$DST -tA" <<<"$1"; }
  v_src=$(q_src "SELECT coalesce(max(version_id),0) FROM kagent.schema_migrations WHERE is_applied")
  v_dst=$(q_dst "SELECT coalesce(max(version_id),0) FROM kagent.schema_migrations WHERE is_applied")
  [[ "$v_src" == "$v_dst" ]] || die "kagent's tables differ (migration $v_src here, $v_dst on the Pi): same kagent version on both OSes first"
  COUNTS="SELECT (SELECT count(*) FROM kagent.session) || ' sessions, ' || (SELECT count(*) FROM kagent.session_task_event) || ' task events'"
  echo "   This OS's own database: $(q_src "$COUNTS"). The Pi's (shared) memory now: $(q_dst "$COUNTS")."
  echo "   --migrate REPLACES the Pi's with this OS's (a backup of the Pi's is made first)."
  if ! $YES; then
    read -rp "   Type yes to replace: " a; [[ "$a" == yes ]] || die "not migrated; nothing changed"
  fi
  say "backup of the Pi's memory"
  bk=$("${SSH[@]}" "f=~/kagent-db-backup-\$(date +%F-%H%M%S).sql.gz; docker exec kagent-db pg_dump -U kagent -d kagent --schema=kagent | gzip > \$f && chmod 600 \$f && echo \$f")
  [[ -n "$bk" ]] || die "backup failed; nothing changed"
  ok "on the Pi: $bk (restore: gunzip -c $bk | docker exec -i kagent-db psql -U kagent -d kagent, after dropping schema kagent)"
  say "stopping kagent's controller while copying"
  kubectl -n "$NS" scale deployment/kagent-controller --replicas=0 >/dev/null
  trap 'kubectl -n "$NS" scale deployment/kagent-controller --replicas=1 >/dev/null' EXIT
  for _ in $(seq 60); do
    [[ "$(kubectl -n "$NS" get deployment kagent-controller -o jsonpath='{.status.replicas}')" =~ ^0?$ ]] && break; sleep 2
  done
  say "copying this OS's memory to the Pi (one transaction: all or nothing)"
  {
    echo 'BEGIN;'
    echo 'SET client_min_messages = warning;'
    # empty kagent's tables on the Pi, keeping the migration bookkeeping
    echo "DO \$t\$ DECLARE r record; BEGIN FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = 'kagent' AND tablename NOT LIKE '%schema_migrations' LOOP EXECUTE format('TRUNCATE kagent.%I CASCADE', r.tablename); END LOOP; END \$t\$;"
    "${SRC[@]}" pg_dump -U postgres -d kagent --data-only --schema=kagent \
      --exclude-table='kagent.*schema_migrations' --disable-triggers --no-owner --no-privileges
    echo 'COMMIT;'
  } | "${SSH[@]}" "$DST" >/dev/null
  kubectl -n "$NS" scale deployment/kagent-controller --replicas=1 >/dev/null; trap - EXIT
  kubectl -n "$NS" rollout status deployment/kagent-controller --timeout=600s >/dev/null \
    || die "copied, but the controller didn't come up: kubectl -n $NS logs deploy/kagent-controller --tail=50"
  ok "migrated: the Pi's memory now has $(q_dst "$COUNTS") (from this OS)"
fi
ready=$(kubectl -n "$NS" get agent hermes -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null || true)
echo "   Agent hermes Ready: ${ready:-unknown} (check: kubectl -n $NS get agent hermes)"
echo "   Undo: bash hermes/kagent/use-shared-db.sh --undo"
