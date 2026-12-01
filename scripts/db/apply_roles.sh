#!/usr/bin/env bash
# Apply scripts/db/roles.sql in both parts (see its header):
#   1. admin part as the branch's default role (schema/database grants, role settings)
#   2. owner part as the migrator (grants on its tables + default privileges)
#   3. self part as the app and read-only roles (their own session defaults), when
#      APP_DATABASE_URL / READONLY_DATABASE_URL are set. Needed on PlanetScale:
#      the admin can't ALTER ROLE ... SET on API-created roles (no ADMIN option).
#
#   ADMIN_DATABASE_URL=postgresql://postgres.<branch>:...@host:5432/postgres?sslmode=verify-full \
#   MIGRATOR_DATABASE_URL=postgresql://cyberx_migrator.<branch>:...@host:5432/postgres?sslmode=verify-full \
#   [APP_DATABASE_URL=...] [READONLY_DATABASE_URL=...] \
#   [APP_ROLE=cyberx_app] [MIGRATOR_ROLE=cyberx_migrator] [READONLY_ROLE=cyberx_readonly] [FIX_OWNERSHIP=1] \
#   scripts/db/apply_roles.sh
set -euo pipefail
: "${ADMIN_DATABASE_URL:?ADMIN_DATABASE_URL is not set}"
: "${MIGRATOR_DATABASE_URL:?MIGRATOR_DATABASE_URL is not set}"
here="$(cd "$(dirname "$0")" && pwd)"
libpq_url() { printf '%s' "${1/postgresql+asyncpg:/postgresql:}"; }
vars=(-v ON_ERROR_STOP=1
      -v app_role="${APP_ROLE:-cyberx_app}"
      -v migrator_role="${MIGRATOR_ROLE:-cyberx_migrator}"
      -v readonly_role="${READONLY_ROLE:-cyberx_readonly}")
admin_vars=("${vars[@]}")
[ -n "${FIX_OWNERSHIP:-}" ] && admin_vars+=(-v fix_ownership=1)

psql "$(libpq_url "$ADMIN_DATABASE_URL")" -q "${admin_vars[@]}" -f "$here/roles.sql"
psql "$(libpq_url "$MIGRATOR_DATABASE_URL")" -q "${vars[@]}" -v as_owner=1 -f "$here/roles.sql"
[ -n "${APP_DATABASE_URL:-}" ] && psql "$(libpq_url "$APP_DATABASE_URL")" -q "${vars[@]}" -v as_self=1 -f "$here/roles.sql"
[ -n "${READONLY_DATABASE_URL:-}" ] && psql "$(libpq_url "$READONLY_DATABASE_URL")" -q "${vars[@]}" -v as_self=1 -f "$here/roles.sql"
exit 0
