-- Least-privilege grants for the CyberX portal database (PlanetScale Postgres).
--
-- Idempotent; safe to re-run. MUST be re-run after a backup restore: a restore
-- lands on a NEW branch where role passwords are reset (docs/CLOUDFLARE_MIGRATION.md,
-- "Restore runbook").
--
-- The login roles themselves are created in the PlanetScale dashboard/API
-- (branch -> Roles; PlanetScale generates the passwords; verify exact UI),
-- not here. This script only sets privileges. Run it as the branch's admin
-- (default) role:
--
--   psql "$ADMIN_DATABASE_URL" -v ON_ERROR_STOP=1 \
--     -v app_role=cyberx_app -v migrator_role=cyberx_migrator -v readonly_role=cyberx_readonly \
--     [-v fix_ownership=1] -f scripts/db/roles.sql
--
-- Roles:
--   migrator_role  owns the schema; used ONLY by CI (`alembic upgrade head`) and
--                  by pg_restore during the Supabase import. Never given to the app.
--   app_role       portal container + queue consumer (Hyperdrive): DML only, no DDL.
--   readonly_role  edge session checks, nightly pg_dump to R2, reporting.
--
-- fix_ownership=1 reassigns every object in public to migrator_role. Needed if
-- the restore was not run as the migrator. Requires the admin to be a member of
-- migrator_role (or superuser); verify on PlanetScale before relying on it.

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

-- Existing objects.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"app_role";
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO :"app_role";
GRANT SELECT ON ALL TABLES IN SCHEMA public TO :"readonly_role";
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO :"readonly_role";

-- Objects the migrator creates later (each Alembic migration).
ALTER DEFAULT PRIVILEGES FOR ROLE :"migrator_role" IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app_role";
ALTER DEFAULT PRIVILEGES FOR ROLE :"migrator_role" IN SCHEMA public
  GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO :"app_role";
ALTER DEFAULT PRIVILEGES FOR ROLE :"migrator_role" IN SCHEMA public
  GRANT SELECT ON TABLES TO :"readonly_role";
ALTER DEFAULT PRIVILEGES FOR ROLE :"migrator_role" IN SCHEMA public
  GRANT SELECT ON SEQUENCES TO :"readonly_role";

-- The app must never run DDL or TRUNCATE.
REVOKE TRUNCATE, REFERENCES, TRIGGER ON ALL TABLES IN SCHEMA public FROM :"app_role";

-- Sane per-role limits (tune after observing Insights).
ALTER ROLE :"app_role" SET statement_timeout = '120s';
ALTER ROLE :"app_role" SET idle_in_transaction_session_timeout = '120s';
ALTER ROLE :"readonly_role" SET default_transaction_read_only = on;

COMMIT;

\echo 'roles.sql: grants applied for' :app_role :migrator_role :readonly_role
