-- Least-privilege grants for the CyberX portal database (PlanetScale Postgres).
--
-- Idempotent; safe to re-run. MUST be re-run after a backup restore: a restore
-- lands on a NEW branch where role passwords are reset (docs/CLOUDFLARE_MIGRATION.md,
-- "Restore runbook").
--
-- Create the three login roles first (dashboard: Settings -> Roles -> New role,
-- or `pscale role create`; PlanetScale generates the passwords). Dashboard roles can
-- also enable pg_strict at creation. Usernames on
-- PlanetScale carry a branch suffix (e.g. cyberx_app.<branchid>); pass the role
-- name as it appears in pg_roles.
--
-- Two parts, because PlanetScale's default `postgres` role is NOT a superuser:
-- it can't GRANT on, or set default privileges for, objects it doesn't own.
--
--   admin part  (run as the default role): schema/database grants, role settings
--   owner part  (run as the migrator, which owns every table): table/sequence
--               grants and default privileges for future migrations
--
-- Use scripts/db/apply_roles.sh, which runs both in the right order:
--   ADMIN_DATABASE_URL=... MIGRATOR_DATABASE_URL=... scripts/db/apply_roles.sh
--
-- Roles:
--   migrator_role  owns the schema; used ONLY by CI (`alembic upgrade head`) and
--                  by pg_restore during the Supabase import. Never given to the app.
--   app_role       portal container + queue consumer (Hyperdrive): DML only, no DDL.
--   readonly_role  edge session checks, nightly pg_dump to R2, reporting.
--
-- fix_ownership=1 (admin part) reassigns every object in public to migrator_role,
-- needed only if objects were created by another role (a PlanetScale restore keeps
-- roles and ownership, so normally not). It requires the admin to be able to
-- SET ROLE to the migrator (membership); not documented by PlanetScale.

\set ON_ERROR_STOP on

-- Fail early with a clear message if a role is missing.
SELECT coalesce(string_agg(r, ', '), '') AS missing,
       count(*) > 0 AS has_missing
FROM unnest(ARRAY[:'app_role', :'migrator_role', :'readonly_role']) AS r
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r)
\gset
SELECT set_config('cyberx.missing', :'missing', false) \gset
DO $$
BEGIN
  IF current_setting('cyberx.missing') <> '' THEN
    RAISE EXCEPTION 'roles.sql: missing role(s): % (create them in the PlanetScale dashboard first)',
      current_setting('cyberx.missing');
  END IF;
END $$;

SELECT set_config('cyberx.app_role', :'app_role', false),
       set_config('cyberx.migrator_role', :'migrator_role', false),
       set_config('cyberx.readonly_role', :'readonly_role', false);

\if :{?as_owner}
-- ===================== owner part (run as migrator_role) =====================
SELECT (current_user = :'migrator_role') AS is_migrator \gset
\if :is_migrator
\else
  \echo 'roles.sql: the owner part must run as' :migrator_role '(connected as' :USER ')'
  SELECT 1/0 AS must_run_as_migrator;
\endif

BEGIN;
-- Existing objects.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"app_role";
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO :"app_role";
GRANT SELECT ON ALL TABLES IN SCHEMA public TO :"readonly_role";
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO :"readonly_role";

-- Objects the migrator creates later (each Alembic migration).
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO :"app_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT ON TABLES TO :"readonly_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT ON SEQUENCES TO :"readonly_role";
COMMIT;
\echo 'roles.sql (owner part): object grants applied for' :app_role :readonly_role

\else
-- ===================== admin part (run as the default role) ==================
BEGIN;
-- Only the migrator creates objects in public.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO :"migrator_role";
GRANT USAGE ON SCHEMA public TO :"app_role", :"readonly_role";

DO $$
BEGIN
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I, %I, %I', current_database(),
    current_setting('cyberx.app_role'), current_setting('cyberx.migrator_role'),
    current_setting('cyberx.readonly_role'));
END $$;

\if :{?fix_ownership}
DO $$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT c.relname,
           CASE c.relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW'
                          WHEN 'm' THEN 'MATERIALIZED VIEW' ELSE 'TABLE' END AS kind
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm')
       -- sequences owned by a column follow their table
       OR (n.nspname = 'public' AND c.relkind = 'S'
           AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'a'))
  LOOP
    EXECUTE format('ALTER %s public.%I OWNER TO %I', r.kind, r.relname, current_setting('cyberx.migrator_role'));
  END LOOP;
END $$;
\endif

-- Sane per-role limits (tune after observing Insights). Requires the admin to
-- have ADMIN on these roles (Postgres 16+ CREATEROLE rules).
ALTER ROLE :"app_role" SET statement_timeout = '120s';
ALTER ROLE :"app_role" SET idle_in_transaction_session_timeout = '120s';
ALTER ROLE :"readonly_role" SET default_transaction_read_only = on;
COMMIT;
\echo 'roles.sql (admin part): schema/database grants and role settings applied'
\endif

