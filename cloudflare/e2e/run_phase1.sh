#!/usr/bin/env bash
# Phase 1 end-to-end test, fully local (no Cloudflare account):
#   Postgres 18 (Docker) <- portal container (backend/Dockerfile)
#   webhooks Worker + queue consumer under one `wrangler dev` (shared local queue,
#   local Hyperdrive -> Postgres)
#   cloudflare/e2e/phase1_scenarios.py signs and sends webhooks, checks the DB.
#
# Usage (from anywhere):
#   PYTHON=/path/to/venv/bin/python cloudflare/e2e/run_phase1.sh
# PYTHON must have the backend requirements installed (alembic, cryptography).
# E2E_SKIP_BUILD=1 reuses an existing cyberx-portal:e2e image.
#
# Creates and removes its own containers (cyberx-e2e-pg, cyberx-e2e-portal), a temp
# dir with throwaway keys, and temporary workers/{webhooks,queue-consumer}/.dev.vars
# (wrangler dev's --env-file only reaches the first Worker of a multi-config
# session). Refuses to run if either .dev.vars already exists.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
CF="$ROOT/cloudflare"
PYTHON="${PYTHON:-python3}"
PG_PORT="${E2E_PG_PORT:-55440}"
PORTAL_PORT="${E2E_PORTAL_PORT:-18080}"
WORKER_PORT="${E2E_WORKER_PORT:-8788}"
PG=cyberx-e2e-pg
PORTAL=cyberx-e2e-portal
DB=cyberx_e2e
PG_PASSWORD="e2e-$(date +%s)"
INTERNAL_SECRET="e2e-internal-$RANDOM$RANDOM"
KC_SECRET="e2e-keycloak-$RANDOM$RANDOM"
TMP="$(mktemp -d)"
WRANGLER_PID=""
DEV_VARS=("$CF/workers/webhooks/.dev.vars" "$CF/workers/queue-consumer/.dev.vars")
for f in "${DEV_VARS[@]}"; do
  [ ! -e "$f" ] || { echo "error: $f exists; move it aside before running the e2e test" >&2; exit 2; }
done

cleanup() {
  [ -n "$WRANGLER_PID" ] && kill "$WRANGLER_PID" 2>/dev/null || true
  docker rm -f "$PG" "$PORTAL" >/dev/null 2>&1 || true
  rm -f "${DEV_VARS[@]}"
  rm -rf "$TMP"
}
trap cleanup EXIT

say() { printf '\n== %s\n' "$*"; }
wait_http() { # url timeout_s
  local deadline=$(( $(date +%s) + $2 ))
  until curl -fsS --max-time 3 "$1" >/dev/null 2>&1; do
    [ "$(date +%s)" -lt "$deadline" ] || { echo "timed out waiting for $1" >&2; return 1; }
    sleep 1
  done
}

say "Postgres 18"
docker rm -f "$PG" "$PORTAL" >/dev/null 2>&1 || true
docker run -d --name "$PG" -e POSTGRES_PASSWORD="$PG_PASSWORD" -e POSTGRES_DB="$DB" -p "$PG_PORT:5432" postgres:18-alpine >/dev/null
until docker exec "$PG" pg_isready -U postgres -q; do sleep 1; done
sleep 2

say "Alembic upgrade head"
mkdir -p "$TMP/alembic"
( cd "$TMP/alembic" && DATABASE_URL="postgresql://postgres:$PG_PASSWORD@localhost:$PG_PORT/$DB" SECRET_KEY=e2e \
    "$PYTHON" -m alembic -c "$ROOT/backend/alembic.ini" upgrade head 2>&1 | grep -c "Running upgrade" | xargs echo "migrations applied:" )

say "Seed participants"
docker exec "$PG" psql -U postgres -d "$DB" -qc "
  INSERT INTO users (email, email_normalized, first_name, last_name, country, confirmed, email_status, role, pandas_username)
  VALUES ('alice@e2e.test', 'alice@e2e.test', 'Alice', 'E', 'USA', 'YES', 'UNKNOWN', 'invitee', 'kcuser'),
         ('bob.jones@gmail.com', 'bobjones@gmail.com', 'Bob', 'J', 'USA', 'YES', 'GOOD', 'invitee', NULL),
         ('carol@e2e.test', 'carol@e2e.test', 'Carol', 'C', 'USA', 'YES', 'GOOD', 'invitee', NULL);"

if [ -z "${E2E_SKIP_BUILD:-}" ]; then
  say "Build portal image"
  docker build -q -f "$ROOT/backend/Dockerfile" -t cyberx-portal:e2e "$ROOT" >/dev/null
fi

say "Portal container"
docker run -d --name "$PORTAL" -p "$PORTAL_PORT:8000" --add-host=host.docker.internal:host-gateway \
  -e DATABASE_URL="postgresql://postgres:$PG_PASSWORD@host.docker.internal:$PG_PORT/$DB" \
  -e SECRET_KEY=e2e-secret -e ENVIRONMENT=development -e RUN_MIGRATIONS_ON_START=false \
  -e INTERNAL_API_SECRET="$INTERNAL_SECRET" -e DB_POOL_SIZE=3 -e DB_MAX_OVERFLOW=2 \
  cyberx-portal:e2e >/dev/null
wait_http "http://localhost:$PORTAL_PORT/health" 90

say "Throwaway webhook keys"
"$PYTHON" - "$TMP" <<'PY'
import base64, sys
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
d = sys.argv[1]
k = ec.generate_private_key(ec.SECP256R1())
open(f"{d}/sendgrid.pem", "wb").write(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
pub = base64.b64encode(k.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()
open(f"{d}/sendgrid.pub", "w").write(pub)
PY
umask 077
cat > "${DEV_VARS[0]}" <<EOF
SENDGRID_WEBHOOK_VERIFICATION_KEY=$(cat "$TMP/sendgrid.pub")
KEYCLOAK_WEBHOOK_SECRET=$KC_SECRET
ALLOW_UNSIGNED_WEBHOOKS=false
EOF
cat > "${DEV_VARS[1]}" <<EOF
INTERNAL_API_SECRET=$INTERNAL_SECRET
PORTAL_URL=http://localhost:$PORTAL_PORT
SENDGRID_SINK=hyperdrive
EOF
umask 022

say "wrangler dev (webhooks + queue-consumer)"
(
  cd "$CF"
  CLOUDFLARE_HYPERDRIVE_LOCAL_CONNECTION_STRING_HYPERDRIVE="postgres://postgres:$PG_PASSWORD@localhost:$PG_PORT/$DB" \
  WRANGLER_SEND_METRICS=false \
  exec npx wrangler dev \
    -c workers/webhooks/wrangler.jsonc -c workers/queue-consumer/wrangler.jsonc \
    --port "$WORKER_PORT" --persist-to "$TMP/wrangler-state" \
    --show-interactive-dev-session=false
) > "$TMP/wrangler.log" 2>&1 &
WRANGLER_PID=$!
if ! wait_http "http://localhost:$WORKER_PORT/api/webhooks/health" 90; then
  tail -40 "$TMP/wrangler.log"; exit 1
fi

say "Scenarios"
set +e
E2E_WORKER_URL="http://localhost:$WORKER_PORT" E2E_PG_CONTAINER="$PG" E2E_DB="$DB" \
E2E_PORTAL_CONTAINER="$PORTAL" E2E_PORTAL_URL="http://localhost:$PORTAL_PORT" \
E2E_KEYCLOAK_SECRET="$KC_SECRET" E2E_SENDGRID_PRIVATE_KEY="$TMP/sendgrid.pem" \
  "$PYTHON" "$CF/e2e/phase1_scenarios.py"
status=$?
set -e

if [ "$status" -ne 0 ]; then
  say "wrangler log (last 60 lines)"; tail -60 "$TMP/wrangler.log"
  say "portal log (last 30 lines)"; docker logs --tail 30 "$PORTAL" 2>&1
fi
exit "$status"
