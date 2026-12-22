#!/usr/bin/env bash
# ==============================================================================
#  setup-kagent.sh: prepare kagent-db (Hermes's memory on this Pi) for kagent 1.0
#
#    bash kagentdb/setup-kagent.sh
#
#  Runs ON THE PI, next to the running kagent-db container. hermes/kagent/use-shared-db.sh
#  on the PC calls it over SSH, so you normally don't run it yourself. Safe to re-run.
#
#  1. kagentdb/logins.env (git-ignored, 600): passwords for kagent's two logins, made once
#  2. pgvector in schema "extensions" (kagent's vectorSchema; kagent doesn't create it)
#  3. kagent's own setup.sql (v1.0.0): roles kagent_owner / kagent_readwrite, logins
#     kagent_owner_user / kagent_readwrite_user, schema "kagent", grants
#  Passwords never go on a command line (ps) or to the screen: psql reads them from stdin.
# ==============================================================================
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGINS="$DIR/logins.env"
CONTAINER=${KAGENT_DB_CONTAINER:-kagent-db}
ok()  { echo -e "\033[0;32m✔\033[0m $*"; }
die() { echo -e "\033[0;31m✘\033[0m $*" >&2; exit 1; }

[[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" == true ]] \
  || die "$CONTAINER isn't running here (./install.sh → ai-memory, or: docker compose up -d kagent-db)"
for _ in $(seq 30); do docker exec "$CONTAINER" pg_isready -q -U kagent -d kagent && break; sleep 2; done
docker exec "$CONTAINER" pg_isready -q -U kagent -d kagent || die "$CONTAINER doesn't accept connections yet"

# 1) the two logins' passwords: hex only, so they need no quoting in SQL or in a URL
umask 077; touch "$LOGINS"; chmod 600 "$LOGINS"
for k in KAGENT_OWNER_PASSWORD KAGENT_READWRITE_PASSWORD; do
  if ! grep -qE "^$k=[0-9a-f]{32,}$" "$LOGINS"; then
    sed -i "/^$k=/d" "$LOGINS"
    printf '%s=%s\n' "$k" "$(openssl rand -hex 24)" >> "$LOGINS"
  fi
done
get() { grep -E "^$1=" "$LOGINS" | tail -1 | cut -d= -f2-; }

psql_in() { docker exec -i -e PGOPTIONS=-cclient_min_messages=warning "$CONTAINER" psql --no-psqlrc -v ON_ERROR_STOP=1 -q -U kagent -d kagent; }

# 2) pgvector where kagent looks for it (config.database.vectorSchema = extensions)
psql_in >/dev/null <<'SQL'
CREATE SCHEMA IF NOT EXISTS extensions;
DO $vec$
DECLARE s text;
BEGIN
  SELECT n.nspname INTO s FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
   WHERE e.extname = 'vector';
  IF NOT FOUND THEN
    CREATE EXTENSION vector SCHEMA extensions;
  ELSIF s <> 'extensions' THEN
    ALTER EXTENSION vector SET SCHEMA extensions;
  END IF;
END
$vec$;
SQL
ok "pgvector in schema extensions"

# 3) kagent's setup.sql, in one transaction, variables from stdin
{
  printf '\\set kagent_schema kagent\n'
  printf '\\set kagent_owner_role kagent_owner\n\\set kagent_owner_user kagent_owner_user\n'
  printf '\\set kagent_readwrite_role kagent_readwrite\n\\set kagent_readwrite_user kagent_readwrite_user\n'
  printf "\\\\set kagent_owner_password '%s'\n" "$(get KAGENT_OWNER_PASSWORD)"
  printf "\\\\set kagent_readwrite_password '%s'\n" "$(get KAGENT_READWRITE_PASSWORD)"
  echo 'BEGIN;'
  cat "$DIR/setup.sql"
  # the read/write login registers pgvector's types from this schema when it connects
  echo 'GRANT USAGE ON SCHEMA extensions TO kagent_owner, kagent_readwrite;'
  echo 'COMMIT;'
} | psql_in >/dev/null
ok "kagent roles, logins and schema ready (kagent_owner_user, kagent_readwrite_user, schema kagent)"

tables=$(docker exec "$CONTAINER" psql --no-psqlrc -tAq -U kagent -d kagent \
  -c "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'kagent'")
ok "schema kagent has $tables tables (0 until a kagent controller has connected once)"
