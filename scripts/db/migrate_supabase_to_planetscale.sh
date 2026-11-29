#!/usr/bin/env bash
# One-shot copy of the portal database from Supabase to PlanetScale Postgres.
# Runbook: docs/CLOUDFLARE_MIGRATION.md, "Database cutover runbook".
#
# Usage:
#   SOURCE_DATABASE_URL=postgresql://...supabase...        # direct (5432), not the pooler
#   TARGET_MIGRATOR_URL=postgresql://cyberx_migrator:...@...planetscale.../postgres?sslmode=verify-full
#   TARGET_ADMIN_URL=postgresql://<default role>:...@...   # to re-apply grants afterwards
#   scripts/db/migrate_supabase_to_planetscale.sh dump      # 1. dump Supabase (public schema only)
#   scripts/db/migrate_supabase_to_planetscale.sh restore   # 2. restore into PlanetScale as the migrator
#   scripts/db/migrate_supabase_to_planetscale.sh verify    # 3. compare exact row counts + alembic head
#   scripts/db/migrate_supabase_to_planetscale.sh all       # dump + restore + verify
#
# Needs pg_dump/pg_restore/psql with a major version >= BOTH servers (verify
# Supabase's and PlanetScale's versions; the client must not be older).
# The dump contains personal data: WORK_DIR must be on an encrypted disk, and
# the file is deleted by `cleanup` once the final copy is in R2.
set -euo pipefail

WORK_DIR="${WORK_DIR:-./db-migration}"
DUMP="$WORK_DIR/supabase-final.dump"
mkdir -p "$WORK_DIR"
chmod 700 "$WORK_DIR"

need() { [ -n "${!1:-}" ] || { echo "error: $1 is not set" >&2; exit 2; }; }
# psql/pg_* accept postgresql:// URLs; strip SQLAlchemy driver suffixes if present.
libpq_url() { printf '%s' "${1/postgresql+asyncpg:/postgresql:}"; }

apply_grants() {
  echo "== Applying grants (scripts/db/roles.sql)"
  psql "$(libpq_url "$TARGET_ADMIN_URL")" -q -v ON_ERROR_STOP=1 \
    -v app_role="${APP_ROLE:-cyberx_app}" -v migrator_role="${MIGRATOR_ROLE:-cyberx_migrator}" \
    -v readonly_role="${READONLY_ROLE:-cyberx_readonly}" \
    -f "$(dirname "$0")/roles.sql" > /dev/null
}

dump() {
  need SOURCE_DATABASE_URL
  echo "== Dumping public schema from source"
  # Only the app's schema: Supabase adds auth/storage/realtime/etc. schemas the
  # app never uses (checked: no extensions, RLS policies or auth.* references).
  pg_dump "$(libpq_url "$SOURCE_DATABASE_URL")" \
    --format=custom --compress=6 --schema=public \
    --no-owner --no-privileges --no-subscriptions --no-publications \
    --file="$DUMP"
  sha256sum "$DUMP" | tee "$DUMP.sha256"
  pg_restore --list "$DUMP" | grep -c "TABLE DATA" | xargs echo "tables with data:"
}

restore() {
  need TARGET_MIGRATOR_URL
  [ -f "$DUMP" ] || { echo "error: $DUMP not found (run dump first)" >&2; exit 2; }
  local target; target="$(libpq_url "$TARGET_MIGRATOR_URL")"
  local existing
  existing=$(psql "$target" -qAtc "select count(*) from pg_tables where schemaname='public'")
  if [ "$existing" != "0" ] && [ "${ALLOW_NONEMPTY_TARGET:-}" != "yes" ]; then
    echo "error: target already has $existing tables in public. Refusing to restore over it." >&2
    echo "       Use a fresh branch, or set ALLOW_NONEMPTY_TARGET=yes after checking." >&2
    exit 3
  fi
  need TARGET_ADMIN_URL
  # Grants first: gives the migrator CREATE on public and sets default
  # privileges, so every restored object is owned by the migrator and already
  # readable/writable by the app role.
  apply_grants
  echo "== Restoring into target as the migrator role (objects owned by the migrator)"
  # The dump's CREATE SCHEMA public and COMMENT ON SCHEMA public entries are skipped: public already exists
  # and only the admin may (re)create it.
  pg_restore --list "$DUMP" | grep -vE ' (SCHEMA - public|COMMENT - SCHEMA public) ' > "$WORK_DIR/restore.list"
  pg_restore --dbname="$target" --no-owner --no-privileges --exit-on-error \
    --single-transaction --use-list="$WORK_DIR/restore.list" "$DUMP"
  # Again for the objects that now exist (sequences, tables).
  apply_grants
  echo "== ANALYZE (public tables)"
  psql "$target" -qAt -c "SELECT format('ANALYZE public.%I;', tablename) FROM pg_tables WHERE schemaname = 'public'" \
    | psql "$target" -q -v ON_ERROR_STOP=1
}

counts() {
  # Exact row counts for every table in public, one "table count" per line.
  psql "$1" -qAt -F ' ' <<'SQL'
SELECT format('SELECT %L, count(*) FROM public.%I', tablename, tablename)
FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename
\gexec
SQL
}

verify() {
  need SOURCE_DATABASE_URL; need TARGET_MIGRATOR_URL
  echo "== Comparing exact row counts"
  counts "$(libpq_url "$SOURCE_DATABASE_URL")" > "$WORK_DIR/counts.source"
  counts "$(libpq_url "$TARGET_MIGRATOR_URL")" > "$WORK_DIR/counts.target"
  if diff -u "$WORK_DIR/counts.source" "$WORK_DIR/counts.target"; then
    echo "row counts match ($(wc -l < "$WORK_DIR/counts.source") tables)"
  else
    echo "error: row counts differ (writes during the copy? the portal must be in maintenance mode)" >&2
    exit 4
  fi
  local src tgt
  src=$(psql "$(libpq_url "$SOURCE_DATABASE_URL")" -qAtc "select version_num from alembic_version")
  tgt=$(psql "$(libpq_url "$TARGET_MIGRATOR_URL")" -qAtc "select version_num from alembic_version")
  [ "$src" = "$tgt" ] || { echo "error: alembic_version differs ($src vs $tgt)" >&2; exit 4; }
  echo "alembic_version: $tgt"
  echo "== Sequences (next id must exceed max id)"
  psql "$(libpq_url "$TARGET_MIGRATOR_URL")" -qAt <<'SQL'
SELECT format(
  'SELECT %L AS seq, (SELECT last_value FROM %s) >= coalesce((SELECT max(%I) FROM %s), 0) AS ok',
  s.relname, s.oid::regclass, a.attname, t.oid::regclass)
FROM pg_class s
JOIN pg_depend d ON d.objid = s.oid AND d.deptype = 'a'
JOIN pg_class t ON t.oid = d.refobjid
JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
WHERE s.relkind = 'S'
\gexec
SQL
}

cleanup() {
  rm -f "$DUMP" "$DUMP.sha256" "$WORK_DIR"/counts.* "$WORK_DIR/restore.list"
  echo "removed local dump and counts"
}

case "${1:-}" in
  dump) dump ;;
  restore) restore ;;
  verify) verify ;;
  all) dump; restore; verify ;;
  cleanup) cleanup ;;
  *) sed -n '2,20p' "$0"; exit 1 ;;
esac
