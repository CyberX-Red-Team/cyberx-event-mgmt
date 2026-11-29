# Migration: Render + Supabase → Cloudflare + PlanetScale

Status: **pre-cutover**. Branch `feature/cloudflare-migration` builds the new
path next to the current one. Everything new is behind config flags whose
defaults reproduce today's behaviour, and every new deploy workflow is manual.
Cutover (DNS, deploy triggers, retiring Render/Supabase) is a later PR. See
[Cutover checklist](#cutover-checklist).

Items marked **(verify)** are Cloudflare, PlanetScale or GitHub limits,
prices or features that must be checked against current documentation before
relying on them. They were not verified while writing this.

Contents: [Goals](#goals) · [Architecture](#architecture) · [Component mapping](#component-mapping) ·
[Job inventory](#scheduled-job-inventory) · [Workflow inventory](#workflow-inventory) ·
[Phases](#phases-and-rollback) · [Database](#database-planetscale-postgres) · [Cutover checklist](#cutover-checklist) ·
[Cost model](#cost-model) · [Risks](#risks) · [Open questions](#open-questions)

---

## Goals

* Portal available 24/7 (today it runs on Render Starter and is suspended between events).
* About $20–25/month in total. Today: Render about $31 plus Supabase about $41–45.
* Fix webhook reliability. SendGrid events are currently lost when processing fails.
* No Python app logic, and no Fernet-encrypted data, at the edge. `ENCRYPTION_KEY` stays with the app.

## What the code actually does today

These differ from the brief or the blueprint comments.

| Topic | Finding |
|---|---|
| Migrations | `alembic upgrade head` runs in Render's `startCommand`, not in the FastAPI lifespan. |
| Schedulers | There are **two** in-process APScheduler instances: `app/tasks/scheduler.py` (13 jobs + heartbeat) and `app/services/instance_sync_scheduler.py` (a full instance sync every 2 min, with its **own engine**). There are also **one-shot `date` jobs**: `schedule_invitation_emails()` runs 30 s after an event is activated or its test mode is toggled, and `event_archive_service` cancels them. |
| Reminders | `invitation_reminders` runs every `REMINDER_CHECK_INTERVAL_HOURS` counted from process start, so the time of day depends on the last deploy. |
| `BULK_EMAIL_INTERVAL_MINUTES` | Logged at startup but unused. The batch job is hardcoded to 15 min. |
| Render services | The blueprints mention a "background worker", but none exists; the scheduler runs in the web service. Render runs web Starter ×2, Gotenberg `pserv` Standard ×2 (scaled and suspended on demand), and step-ca `pserv`s created at runtime. |
| DB pool | `pool_size=20, max_overflow=50`, plus the second engine (5+10): up to **85 connections** per process. |
| PgBouncer safety | `prepared_statement_cache_size=0` disabled only SQLAlchemy's cache; asyncpg's own statement cache was still on. |
| TLS URLs | A URL with `?sslmode=verify-full` crashed the app: SQLAlchemy passed `sslmode` straight to `asyncpg.connect()`. Fixed (`app/db_engine.py`). |
| Supabase features | None used. No extensions, RLS, policies or `auth.*`/`storage.*` references. Plain asyncpg/SQLAlchemy only. |
| Webhook auth | Both webhooks **accept unsigned requests** when their key/secret is unset. `/sendgrid/inbound` and `/discord` are unauthenticated stubs. |
| Keycloak handler | Needs app logic (audit log + PowerDNS account assignment), so it can't be a pure SQL consumer. |
| Sessions | `sessions.session_token` is stored in plaintext. |
| Downloads | An nginx `secure_link` mode already existed next to R2 presigned URLs. |
| **Repo hygiene** | A DB dump with personal data had been committed since the initial commit of this public repo. It was purged from history on 2026-11-28; follow-ups are in [Risks](#risks). |

---

## Architecture

```mermaid
flowchart LR
  user([Participants / staff]) -->|events.cyberxredteam.org| edge
  sg([SendGrid]) -->|Event Webhook| hooks
  kc([Keycloak]) -->|events plugin| hooks
  vm([Event VMs / cloud-init]) -->|/dl signed links, /api/license, /api/agent| edge

  subgraph CF[Cloudflare]
    edge[edge Worker<br/>proxy · /dl from R2 · login rate limit · maintenance page]
    hooks[webhooks Worker<br/>ECDSA / HMAC verify → enqueue]
    q[(Queue<br/>webhook-events)]
    dlq[(DLQ)]
    consumer[queue-consumer Worker]
    cron[cron Worker<br/>* * * * *]
    lock[(JobLock<br/>Durable Objects)]
    portal[portal Worker<br/>holds app secrets]
    container[[Portal container<br/>FastAPI · 1 instance · 24/7]]
    sidecars[[Gotenberg / step-ca containers<br/>on demand, Phase 3]]
    r2[(R2<br/>VPN configs · CPE PDFs · TLS bundles · exports)]
    hd{{Hyperdrive}}
  end

  subgraph PS[PlanetScale Postgres · AWS us-east-1]
    prod[(PS-5 production)]
    stg[(PS-5 staging)]
  end

  edge -->|service binding| portal --> container
  edge --> r2
  hooks --> q --> consumer
  q -.after 8 retries.-> dlq
  consumer -->|SendGrid: one txn per message| hd --> prod
  consumer -->|Keycloak: /api/internal/webhooks/keycloak| portal
  cron --> lock
  cron -->|/api/internal/jobs/name| portal
  container -->|asyncpg TLS, small pool| prod
  container --> r2
  container -.Phase 3.-> sidecars
  gha([GitHub Actions]) -->|alembic as migrator| prod
  gha -->|nightly pg_dump, encrypted| r2backup[(R2 backup bucket)]
```

Design choices worth calling out:

* **Two Workers in front of the container.** The *portal* Worker hosts the
  container and is the only Worker given app secrets. It passes them to the
  container as environment variables. The *edge* Worker handles traffic and
  never receives `ENCRYPTION_KEY`. They talk over a service binding.
* **Webhooks get their own hostname** (`webhooks[-staging].cyberxredteam.org`),
  so Phase 1 can go live **while the portal is still on Render**: point
  SendGrid/Keycloak at the new hostname and the consumer writes to Supabase
  through Hyperdrive.
* **SendGrid events are written by the consumer directly** (plain SQL, no app
  logic), so they're stored even while the container is down or restarting.
  The algorithm is implemented twice (`app/services/email_event_ingest.py`,
  `cloudflare/packages/shared/src/sendgrid.ts`). Both are tested against the
  same JSON test vectors, including real Postgres runs in CI.
* **One container instance.** The app keeps in-process state: one-shot
  invitation jobs and login rate-limit caches. Scaling out first needs those
  moved (Phase 4).

---

## Component mapping

| Today (Render / Supabase) | Target (Cloudflare / PlanetScale) | Where |
|---|---|---|
| Render web service (Starter, Python runtime, suspended between events) | Portal container from `backend/Dockerfile`, 1 instance, always on (`onActivityExpired` never stops it; 1-min health ping) | `backend/Dockerfile`, `cloudflare/workers/portal` |
| Render TLS + custom domain | Edge Worker custom domain on `events.cyberxredteam.org` | `cloudflare/workers/edge` |
| Static files served by FastAPI | Workers Static Assets (`frontend/static`, 20 KB), falling back to the app | edge |
| R2 presigned URLs (boto3) | `/dl/{key}?exp&sig`: HMAC-signed, served from the R2 binding (`DOWNLOAD_LINK_MODE=edge`) | `download_service.py`, `edge/src/downloads.ts` |
| In-app login limiter only | Plus Workers Rate Limiting at the edge (10/min per IP+path) **(verify binding syntax)** | edge |
| Render "service unavailable" page | Maintenance page when the container is unreachable or `MAINTENANCE_MODE=true` | `edge/src/maintenance.ts` |
| `POST /api/webhooks/sendgrid` (per-event commits, 200 on error) | Webhooks Worker → Queue → consumer, one transaction per message, retries + DLQ | `workers/webhooks`, `workers/queue-consumer` |
| `POST /api/webhooks/keycloak` | Webhooks Worker → Queue → consumer → `/api/internal/webhooks/keycloak` | same |
| APScheduler (2 schedulers) | Cron Trigger every minute → DO lease lock → `/api/internal/jobs/{name}`; `SCHEDULER_MODE=external` | `workers/cron`, `app/api/routes/internal.py` |
| Gotenberg `pserv` (scaled/suspended via Render API) | Gotenberg container that sleeps when idle **(Phase 3)** | `app/services/sidecar_manager.py` (`CloudflareSidecarManager` stub) |
| step-ca `pserv` per CA chain (created via Render API) | Named step-ca container per chain **(Phase 3)** | same |
| `alembic upgrade head` at start | Deploy step with the migration role (`RUN_MIGRATIONS_ON_START=false`) | `deploy-cloudflare-*.yml`, `docker-entrypoint.sh` |
| Supabase Pro (prod + staging) | PlanetScale Postgres PS-5 ×2 (prod, staging) | [Database](#database-planetscale-postgres) |
| Supabase backups | PlanetScale backups (daily, 30 days + protected event snapshots) **plus** a nightly encrypted `pg_dump` to R2 | `scripts/db/backup_to_r2.sh`, `db-backup-to-r2.yml` |
| cipherbot on Render + Render Redis (separate repo) | Always-on lite container; Redis → SQLite-backed Durable Object | [cipherbot](#out-of-scope-cipherbot) |

---

## Scheduled job inventory

Every job needs Python app logic, so each is driven over HTTP and none is
reimplemented in a Worker. The cron schedule lives in
`cloudflare/workers/cron/src/schedule.ts`; a pytest checks that its job names
match `app/tasks/registry.py`.

| Job (registry name) | APScheduler today | Touches | Event-only | Cron plan |
|---|---|---|---|---|
| `scheduler_status_heartbeat` | 60 s | `scheduler_status` | – | Stays in-process (external mode too); each cron run also upserts the `external-cron` row |
| `email_discovery` | 2 h | users, participations → `email_queue` (workflows) | yes | every 120 min at :03 |
| `email_batch_processor` | 15 min (hardcoded) | `email_queue`, SendGrid API, `email_events` | yes | every 15 min. Later replaced by the paced outbound queue ([below](#outbound-email-design-later-phase)) |
| `session_cleanup` | 1 h | `sessions` | no | hourly at :07 |
| `invitation_reminders` | every 24 h from process start | `email_queue`, audit | yes | **daily 15:00 UTC** (`REMINDER_HOUR_UTC`): a fixed daytime hour, not midnight |
| `instance_status_sync` | 30 s | BUILDING instances, OpenStack/DO APIs | yes | every minute, `passes=2` (30 s apart) |
| `instance_full_sync` (2nd scheduler) | 2 min, own engine | all instances, provider APIs | yes | every 2 min at :01. External mode doesn't start the 2nd scheduler or its engine. |
| `redirector_status_sync` | 120 s | SSH to redirectors (decrypted keys) | yes | every 2 min |
| `license_slot_reaper` | 60 s | `license_slots` | yes | every minute |
| `keycloak_sync` | 5 min (no-op unless `PASSWORD_SYNC_ENABLED`) | Keycloak admin API, decrypted passwords | yes | every 5 min at :02 |
| `agent_task_timeout` | 5 min | agent tasks | yes | every 5 min at :04 |
| `vpn_import` | 30 s | import jobs, R2 | no | every minute, `passes=2` |
| `vpn_delete` | 30 s | delete jobs | no | every minute, `passes=2` |
| `vpn_import_cleanup` | 24 h from start | import jobs | no | daily 04:10 UTC |
| `vpn_delete_cleanup` | 24 h from start | delete jobs | no | daily 04:20 UTC |
| `data_retention` | cron 03:30 UTC | many tables, audit | no | daily 03:30 UTC (unchanged) |
| `invitation_emails_event_{id}_{test\|prod}` | one-shot `date`, +30 s | `email_queue` | – | **Stays in-process** in both modes (scheduled and cancelled at runtime). Lost if the container restarts within those 30 s, same as today. Phase 4: move to a Queue message with `delaySeconds`. |

Overlap protection: a SQLite-backed Durable Object per job holds a lease
(`leaseSeconds` per job, longer than its worst case), and the portal also
returns 409 when the same job is already running in-process.
`PAUSE_EVENT_JOBS=true` skips event-only jobs between events, cutting log
noise and calls to OpenStack, DigitalOcean, SSH and Keycloak.
`DISABLED_JOBS` turns off individual jobs.

## Workflow inventory

| Workflow | Trigger | Deploys / touches | Secrets | Plan |
|---|---|---|---|---|
| `test.yml` | push `staging`; PRs → main/staging; `workflow_call` | pytest + integration on PG15; **new** `cloudflare` job (Vitest incl. real-PG consumer tests) | `GITHUB_TOKEN` | Keep. Gates staging deploys (now including Vitest). |
| `lint.yml` | PRs → main/staging | ruff, bandit, radon, pip-audit, compose check, docs; **new** Workers typecheck/ESLint/`wrangler --dry-run`, backend image build (no push) | – | Keep |
| `deploy-staging.yml` | `workflow_run` "Run Tests" success on push to `staging`; manual | Render deploy hook, poll `/health` commit, smoke test | `STAGING_DEPLOY_HOOK_URL` | **Remove at cutover** |
| `deploy-production.yml` | tags `v*`; manual (deploy / resume / suspend) | Render deploy hook; Render API resume/suspend | `PRODUCTION_DEPLOY_HOOK_URL`, `RENDER_API_KEY`, `PRODUCTION_RENDER_SERVICE_ID` | **Remove at cutover** |
| `deploy.yml` | manual only; self-described "legacy - disabled" | SSH deploy to a VM (unused since the Render move; no other workflow calls it) | `STAGING_SSH_KEY/HOST/USER`, `PRODUCTION_SSH_KEY/HOST/USER` | **Remove at cutover** (verified unused) |
| `reset-staging-db.yml` | manual + confirmation | drops staging tables + `alembic_version` | `STAGING_DATABASE_URL` | Keep; point the secret at PlanetScale staging (**migration role**: it runs DDL) |
| `seed-staging-data.yml` | manual + confirmation | seeds staging | `STAGING_DATABASE_URL` | Keep; same secret |
| **new** `deploy-cloudflare-staging.yml` | manual | tests → alembic (migrator) → wrangler deploy → `/health` via edge | `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `PLANETSCALE_MIGRATION_DATABASE_URL` (env `cloudflare-staging`); var `CLOUDFLARE_EDGE_URL` | Flip to `workflow_run` at cutover |
| **new** `deploy-cloudflare-production.yml` | manual, main/`v*` only, env with required reviewers | same | same (env `cloudflare-production`) | Flip to `push: tags: v*` at cutover |
| **new** `db-backup-to-r2.yml` | manual (schedule commented out) | encrypted `pg_dump` → R2 | `BACKUP_DATABASE_URL`, `BACKUP_PASSPHRASE`, `R2_BACKUP_ACCESS_KEY_ID`, `R2_BACKUP_SECRET_ACCESS_KEY`, `CLOUDFLARE_ACCOUNT_ID` (envs `db-backup-<env>`); var `R2_BACKUP_BUCKET` | Enable the nightly schedule at cutover |

---

## Phases and rollback

### Phase 1: webhooks (implemented on this branch)

Usable while still on Render and Supabase.

Python fixes (live on Render as soon as this merges; they need no Cloudflare):
* SendGrid batch in **one transaction**: `INSERT … ON CONFLICT (sendgrid_event_id) DO NOTHING RETURNING`, then
  status replay for new events only, in arrival order, with the existing
  `event_ts >= email_status_timestamp` rule. User rows are locked `FOR UPDATE`.
* **5xx on processing errors** so SendGrid retries (it used to return 200), and 400 on malformed JSON.
* Keycloak signature values are no longer logged. A mismatch logs lengths only, at DEBUG.
* Migration `20261128_000000`: deletes duplicate `sendgrid_event_id` rows (keeping the lowest id), then adds a plain unique index.
  Verified on PostgreSQL 15: duplicates removed, NULLs kept, `ON CONFLICT` resolves to the index.

Cloudflare (deploy when ready):
1. Create the queues `cyberx-webhook-events-<env>` and `cyberx-webhook-events-dlq-<env>`.
2. Create Hyperdrive `cyberx-db-<env>` → **Supabase direct connection** (later PlanetScale), and paste its id into `queue-consumer/wrangler.jsonc`.
3. Set the secrets (`SENDGRID_WEBHOOK_VERIFICATION_KEY`, `KEYCLOAK_WEBHOOK_SECRET`, `INTERNAL_API_SECRET`) and set `INTERNAL_API_SECRET` on Render too.
4. Deploy `webhooks` and `queue-consumer`. Test with SendGrid's "Test your integration" button on staging.
5. Point SendGrid's Event Webhook URL and the Keycloak plugin at `https://webhooks[-staging].cyberxredteam.org/api/webhooks/{sendgrid,keycloak}`.

Rollback: point SendGrid/Keycloak back at `…events…/api/webhooks/*`. The
Python handlers stay in place. Anything in the queue still drains, and
duplicates are harmless thanks to the unique index.

### Phase 2: external cron (groundwork implemented)

1. Deploy `cron` with `SCHEDULER_ENABLED=false` (it does nothing).
2. Set `SCHEDULER_MODE=external` on the portal **and** `SCHEDULER_ENABLED=true` on cron, in the same change window.
3. Watch the `external-cron` row in `scheduler_status` and the Workers logs.

Rollback: `SCHEDULER_MODE=apscheduler` (restart) and `SCHEDULER_ENABLED=false`.
Never have both enabled: jobs would run twice. They are idempotent enough to
survive a short overlap, but emails could be queued twice.

Follow-up: the admin "Scheduler" page reads only the `web-service` row. Add the `external-cron` row to that page.

### Phase 3: portal on Cloudflare Containers + DB on PlanetScale (skeleton on this branch)

1. Provision PlanetScale (see [Database](#database-planetscale-postgres)), create roles, run `roles.sql`.
2. Deploy staging via `deploy-cloudflare-staging.yml`; test through the `workers.dev` edge URL.
3. Implement `CloudflareSidecarManager` (Gotenberg and step-ca containers). **Until then, CPE PDF generation and step-ca don't work on the Cloudflare
   staging portal**: Render's private network isn't reachable from Cloudflare.
4. Cutover (separate PR), following the [checklist](#cutover-checklist).

Rollback: switch the edge Worker's route off (or set DNS back to Render),
resume the Render service, and set `DATABASE_URL` back. If writes already
happened on PlanetScale, dump them back with the same script, swapping source
and target. Keep Supabase and Render for **14 days** after cutover.

### Phase 4 (later)

Outbound email via Queue ([design](#outbound-email-design-later-phase));
one-shot invitation jobs → delayed queue messages; rate-limit state → Durable
Object; then more than one container instance becomes possible.

---

## Edge Worker

* Blocks `/api/internal/*` (404), so only the cron and consumer Workers reach those routes, over their own service binding.
* Sets `X-Forwarded-For: CF-Connecting-IP` and `X-Forwarded-Proto: https`. The container runs uvicorn with `--proxy-headers --forwarded-allow-ips '*'`,
  which is safe **only** because the container has no public ingress. Without it, the app's IP-based login limiter would see one IP for everyone.
* The maintenance page is served when the container fetch throws, or returns 502/503/504 **without** `X-CyberX-App`.
  The app now sets that header on every response, so its own 503s (for example "Gotenberg not ready") pass through unchanged.
* `session.ts` validates sessions read-only (`sessions` JOIN `users`, no encrypted columns) for future edge uses.
  The portal remains the authority on every request.

## Container sizing

Measured locally (Docker, hard 512 MiB limit, `linux/arm64`, PostgreSQL 15). All 15 jobs were run through `/api/internal/jobs`:

| Measurement | Value |
|---|---|
| RSS after startup + all jobs + a few pages | **140 MiB** |
| CPE stack (python-docx, reportlab, pypdf, Pillow, cairosvg, pdfplumber) + boto3 + paramiko, fresh interpreter | 80 MiB max RSS (≈65 MiB over a bare interpreter) |
| Image size | 547 MB |

The expected peak with CPE issuance loaded is about 220–280 MiB, which fits 512 MiB
with headroom. But end-to-end bulk CPE generation (Gotenberg + R2) was **not**
exercised locally. Plan: staging uses the custom 512 MiB / ¼ vCPU instance
type **(verify custom instance syntax and availability)**. Production starts on
`basic` (1 GiB) until a staging bulk-issue run of about 200 certificates stays under
350 MiB. Then switch production to 512 MiB.

## Sidecars

`SidecarManager` (`app/services/sidecar_manager.py`) abstracts
start/stop/create/status/delete. `RenderSidecarManager` wraps the unchanged
`RenderServiceManager`; `stepca_service.py` and `admin_cpe.py` use the
interface. Phase 3 plan for `CloudflareSidecarManager`:

* A sidecar control Worker owns `GotenbergContainer` (one named instance,
  `sleepAfter` about 5 min) and `StepCAContainer` (named `stepca-<chain id>`;
  CA material passed via per-instance `startAndWaitForPorts({ startOptions: { envVars } })`
  **(verify)**). Calls are authenticated with `INTERNAL_API_SECRET`.
* Open question: the portal container reaches the sidecars through that
  Worker over its public URL, or via container outbound interception
  (`outboundByHost` in `@cloudflare/containers`) **(verify)**.
* `ca_chains.render_service_id` keeps its name and holds the platform's id.

## Outbound email design (later phase)

```mermaid
flowchart LR
  app[Portal: EmailQueueService.enqueue] -->|row in email_queue| db[(Postgres)]
  planner[cron: email_planner every minute] -->|claim due rows| db
  planner -->|one message per email, delaySeconds by domain pacing| oq[(Queue: outbound-email)]
  oq --> sender[sender Worker or portal endpoint]
  sender -->|EmailProvider interface| sg[SendGrid] & ses[Amazon SES]
  sender -->|status, provider message id| db
```

* **Provider-agnostic.** An `EmailProvider` protocol (`send(message) -> ProviderResult`) with
  `SendGridProvider` (current code) and `SesProvider`. The template rendering,
  suppression checks and guardian copies stay in Python. Sending can stay in
  the portal (a `/api/internal/email/send` endpoint the queue drives) or move
  to a Worker that receives fully rendered messages. The first option is
  simpler and keeps API keys in one place.
* **Per-domain pacing.** Domain classes are `slow` (`yahoo.com`, `aol.com`, `me.com`, `icloud.com`, `mac.com`; extendable)
  and `normal` (all other domains). Slow domains go in small batches (e.g. 20 per 10 minutes
  per domain); normal domains at the current rate (50 per run). The planner
  enforces pacing by setting `delaySeconds` (max 12 h **(verify)**) and keeps
  per-domain counters in a Durable Object, so pacing holds across planner runs.
* **Time-of-day.** Reminder and invitation campaigns are released at a fixed
  daytime hour (`REMINDER_HOUR_UTC`, default 15:00 UTC). Transactional mail
  (password reset, confirmations) is never delayed.
* **Feedback.** Bounces and complaints already flow back through the webhook
  queue (SendGrid now; SES via SNS → HTTPS → the same webhooks Worker later)
  into `users.email_status`. That feeds the suppression the planner already
  applies.

---

## Database: PlanetScale Postgres

### Choice and sizing

* **Production:** PS-5, single node, AWS **us-east-1** (Render ran in Virginia; the portal container should be placed in eastern North America **(verify container placement controls / location hints)**).
  The DB is about 30 MB. If memory gets tight (Insights shows cache misses or OOM webhooks), move to PS-10.
* **Staging:** a **separate PS-5 database**, not a branch of production. A
  branch starts from production data (participants' personal data in staging)
  and is billed as its own cluster anyway **(verify branch pricing; if a
  smaller dev-branch size exists for Postgres, it is an option only if it can
  start empty)**. Cost: about $5/month.
* Single node means no HA: PlanetScale maintenance or a node failure means
  downtime **(verify maintenance windows, and whether PS-5 has a replica option)**.

### Connections

| Client | Path | Settings |
|---|---|---|
| Portal container | direct `:5432` | `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=5`, `DB_POOL_RECYCLE_SECONDS=1800`, `DB_SSL_MODE=verify-full`, `DB_APPLICATION_NAME=cyberx-portal-<env>` (set in `portal/wrangler.jsonc`) |
| If using PlanetScale's PgBouncer `:6432` | | add `DB_PGBOUNCER_MODE=true` (asyncpg `statement_cache_size=0` + unique prepared-statement names). Session features (advisory locks, `LISTEN`) are not used by the app. |
| Queue consumer / edge | Hyperdrive | postgres.js `max: 5`, `fetch_types: false`. Hyperdrive does its own pooling. |
| CI migrations | direct | migrator role, NullPool |

Verify the PS-5 connection limit before cutover. The old 85-connection ceiling would exceed it.

### Roles (least privilege)

Created in the PlanetScale dashboard (the default role is used only by admins), then granted by `scripts/db/roles.sql`:

| Role | Used by | Privileges |
|---|---|---|
| `cyberx_migrator` | CI `alembic upgrade head`, `pg_restore` during import, `reset-staging-db` | Owns all objects; `CREATE` on `public` |
| `cyberx_app` | portal container, queue consumer (Hyperdrive) | `SELECT/INSERT/UPDATE/DELETE` + sequence usage; no DDL, no TRUNCATE; `statement_timeout=120s`, `idle_in_transaction_session_timeout=120s` |
| `cyberx_readonly` | nightly backup, edge session checks, reporting | `SELECT` only, `default_transaction_read_only=on` |

Default privileges mean tables that future migrations create are covered
automatically. Tested locally: the app role can write rows but can't create
tables or truncate, the read-only role can't write, and default privileges
apply to new tables.

Recommended after go-live: enable **`pg_strict`** for `cyberx_app` (blocks
`UPDATE`/`DELETE` without `WHERE`). Roll it out in warning mode on staging first.

### Backups

PlanetScale default: a backup every 12 hours, kept 2 days; the PITR window starts at the oldest retained backup **(verify)**. Configure:

1. **Daily custom schedule, 30-day retention.** Database → Backups → add a
   schedule (daily, keep 30 days) for production; staging can keep the default.
   This widens PITR to about 30 days **(verify that PITR follows retention)**.
2. **Event snapshots.** Before and after each event, take a manual backup
   with **"Prevent backup deletion"** on. Name them `pre-event-<year>` and
   `post-event-<year>`. Also run `db-backup-to-r2.yml` with `label=pre-event-<year>`
   (or `post-event-<year>`). That lands under `snapshots/` in R2 and is kept until deleted by hand.
3. **Off-provider nightly.** `db-backup-to-r2.yml` runs `pg_dump` as `cyberx_readonly` →
   AES-256 → R2 bucket `cyberx-db-backups` (separate from the app bucket, with an
   API token scoped to it only). R2 lifecycle rule: delete `*/nightly/` after 35
   days. About 30 MB × 35 ≈ 1 GB, within R2's free tier **(verify)**.
4. **Restore drill** once before cutover and once a year: restore a backup to a new branch, run the
   steps below, and time them.

### Restore runbook

A PlanetScale backup restores to a **new branch**. On that branch, extensions
must be reinstalled (the app uses none) and **role passwords are reset**.

1. Restore the backup to a new branch (e.g. `restore-YYYYMMDD`).
2. On the new branch, reset the passwords for `cyberx_app`, `cyberx_migrator` and `cyberx_readonly` (dashboard).
3. `psql "$ADMIN_URL" -v app_role=cyberx_app -v migrator_role=cyberx_migrator -v readonly_role=cyberx_readonly -v fix_ownership=1 -f scripts/db/roles.sql`
4. Check: `select version_num from alembic_version;` and row counts for `users`, `event_participations` and `email_events`.
5. Repoint the apps. `wrangler secret put DATABASE_URL --env production` (portal Worker), update both Hyperdrive configs
   (`wrangler hyperdrive update <id> --connection-string=…`), and update the GitHub secrets
   `PLANETSCALE_MIGRATION_DATABASE_URL` and `BACKUP_DATABASE_URL`. Then redeploy the portal so the container restarts.
6. Optionally promote the branch to be the production branch **(verify)**, or keep using it under its new name.

From an R2 dump: download it, run `openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:BACKUP_PASSPHRASE -in X.dump.enc -out X.dump`,
then `scripts/db/migrate_supabase_to_planetscale.sh restore` with `WORK_DIR` containing `supabase-final.dump`, against an empty branch.

### Database cutover runbook (Supabase → PlanetScale)

Tested end to end locally (PG15 → PG15). It takes minutes for a 30 MB database.

1. **T-7 days.** Provision both PlanetScale databases and roles. Run `roles.sql`. Do a rehearsal into **staging**:
   `SOURCE_DATABASE_URL=<supabase staging direct> TARGET_MIGRATOR_URL=… TARGET_ADMIN_URL=… scripts/db/migrate_supabase_to_planetscale.sh all`.
   Point the Cloudflare staging portal at it and test.
2. **T-0.** Set `MAINTENANCE_MODE=true` on the edge (or suspend Render) so there are no writes. Point SendGrid at the webhooks Worker. Its queue buffers events while the DB moves.
3. `…/migrate_supabase_to_planetscale.sh all` against production. It refuses a non-empty target, then checks exact row counts per table, `alembic_version` and sequences.
4. Keep a final Supabase copy: `BACKUP_LABEL=final-supabase DATABASE_URL=<supabase> scripts/db/backup_to_r2.sh`.
5. Switch `DATABASE_URL` (portal secret) and the Hyperdrive config to PlanetScale (app role). Deploy. Smoke test.
6. Lift maintenance mode, then run `migrate_supabase_to_planetscale.sh cleanup` on the machine used.
7. Keep Supabase paused but not deleted for 14 days.

Client tools must be at least as new as both servers' major versions **(verify Supabase and PlanetScale Postgres versions)**.

---

## Secrets and variables

New app settings (all default to current behaviour):

| Setting | Default | Purpose |
|---|---|---|
| `SCHEDULER_MODE` | `apscheduler` | `external` = periodic jobs come from the cron Worker |
| `INTERNAL_API_SECRET` | `""` (routes 404) | shared secret for `/api/internal/*` |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` / `DB_POOL_RECYCLE_SECONDS` / `DB_POOL_TIMEOUT_SECONDS` | 20 / 50 / -1 / 30 | pool |
| `DB_SSL_MODE` / `DB_SSL_ROOT_CERT` | `""` | `require` / `verify-ca` / `verify-full`; URL `sslmode` is honoured too |
| `DB_PGBOUNCER_MODE` | `false` | transaction-pooler safety |
| `DB_APPLICATION_NAME` | `""` | `pg_stat_activity` / Insights |
| `SIDECAR_PROVIDER` / `CLOUDFLARE_SIDECAR_URL` | `render` / `""` | sidecar platform |
| `DOWNLOAD_LINK_MODE=edge` (+ `DOWNLOAD_SECRET`, `DOWNLOAD_BASE_URL`) | `r2` | edge-served downloads |
| `RUN_MIGRATIONS_ON_START` (container env) | `true` | `false` when CI runs migrations |
| `GIT_COMMIT` (image build arg) | – | reported by `/health` |

Cloudflare Worker secrets and bindings, per Worker: see `cloudflare/README.md`.
The portal Worker receives every app secret in `CONTAINER_ENV_KEYS`
(`cloudflare/workers/portal/src/env.ts`). Set them with
`wrangler secret put <NAME> --env <env>`. Locally they go in `.dev.vars` (gitignored).

---

## Cutover checklist

Separate PR. Do staging first, then production about a week later.

**Provision**
- [ ] Cloudflare: Workers Paid plan; queues and DLQs per env; Hyperdrive per env; R2 backup bucket + lifecycle rule + scoped API token; custom domains `webhooks[-staging].cyberxredteam.org`.
- [ ] PlanetScale: prod + staging PS-5 in us-east-1; roles `cyberx_app`, `cyberx_migrator`, `cyberx_readonly`; `roles.sql`; daily 30-day backup schedule; IP restrictions or private connectivity as appropriate (private connectivity alone does not block public access); webhooks for `branch.anomaly`, `branch.out_of_memory`, `branch.start_maintenance`, `cluster.storage`.
- [ ] GitHub environments: `cloudflare-staging`, `cloudflare-production` (**required reviewers**), `db-backup-staging`, `db-backup-production`.

**Secrets added**
- [ ] `CLOUDFLARE_API_TOKEN` (Workers Scripts:Edit, Containers, Queues, Hyperdrive, Workers Routes, R2 **(verify token permission names)**), `CLOUDFLARE_ACCOUNT_ID`
- [ ] `PLANETSCALE_MIGRATION_DATABASE_URL` (migrator role) per env
- [ ] App role URL: **not** a GitHub secret. It's a portal Worker secret (`DATABASE_URL`) and in Hyperdrive.
- [ ] `BACKUP_DATABASE_URL` (readonly role), `BACKUP_PASSPHRASE`, `R2_BACKUP_ACCESS_KEY_ID`, `R2_BACKUP_SECRET_ACCESS_KEY`; var `R2_BACKUP_BUCKET`; var `CLOUDFLARE_EDGE_URL`
- [ ] `STAGING_DATABASE_URL` → PlanetScale staging **migrator** URL (reset/seed run DDL; default privileges keep the app role working after a reset). These workflows need no other change.

**Traffic**
- [ ] Uncomment the `routes` in `edge/wrangler.jsonc` for the env; deploy. Move DNS for `[staging.]events.cyberxredteam.org` to the Worker custom domain (remove the Render CNAME).
- [ ] SendGrid Event Webhook and the Keycloak plugin → webhooks Worker hostname (if not done in Phase 1).
- [ ] Event VMs: cloud-init download links switch automatically with `DOWNLOAD_LINK_MODE=edge`. Links in VMs that are already running keep working until they expire.

**Workflows**
- [ ] Remove `deploy-staging.yml`, `deploy-production.yml` (Render) and `deploy.yml` (legacy SSH; manual-only, marked disabled, unused).
- [ ] `deploy-cloudflare-staging.yml`: add `workflow_run: { workflows: ["Run Tests"], types: [completed], branches: [staging] }` with the same success/push guard as today's staging deploy.
- [ ] `deploy-cloudflare-production.yml`: add `push: tags: ['v*']`.
- [ ] `db-backup-to-r2.yml`: uncomment the nightly schedule.
- [ ] Update `CI_CD_SETUP.md` (remove the "pre-cutover" markers).

**Secrets removed (after the 14-day fallback window)**
- [ ] `RENDER_API_KEY`, `PRODUCTION_RENDER_SERVICE_ID` (and any `STAGING_RENDER_SERVICE_ID`), `STAGING_DEPLOY_HOOK_URL`, `PRODUCTION_DEPLOY_HOOK_URL`
- [ ] `STAGING_SSH_KEY`, `STAGING_HOST`, `STAGING_USER`, `PRODUCTION_SSH_KEY`, `PRODUCTION_HOST`, `PRODUCTION_USER`
- [ ] App settings: `RENDER_OWNER_ID`, `RENDER_REPO_URL`, `GOTENBERG_RENDER_SERVICE_ID` (once `SIDECAR_PROVIDER=cloudflare`)
- [ ] Delete Render services (web ×2, Gotenberg ×2, step-ca), Render Redis (after cipherbot moves), and the Supabase projects (after a final dump in R2).

**Scheduler**
- [ ] `SCHEDULER_MODE=external` on the portal **and** `SCHEDULER_ENABLED=true` on cron, together.

---

## Cost model

Monthly, 30 days. Prices from memory: **all of them need verifying** against
current Cloudflare and PlanetScale pricing before deciding.

| Item | Assumption | $/month |
|---|---|---|
| Workers Paid plan | base subscription; includes Workers requests/CPU, Queues ops, Durable Objects, Cron, Hyperdrive, Static Assets at this scale | 5.00 |
| Portal container, production | `basic` 1 GiB / ¼ vCPU / 4 GB disk, 24/7. Memory ≈ 1 GiB × 2.59 M s × $0.0000025 ≈ 6.5; CPU billed on **active** usage, ~10 % of ¼ vCPU ≈ 1.3; disk ≈ 0.7; minus included allowances (25 GiB-h, 375 vCPU-min, 200 GB-h) | ≈ 7.5–8.5 |
| …same at 512 MiB custom | memory halves | ≈ 4.5–5 |
| Portal container, staging | 512 MiB 24/7 ≈ 4.5; with `KEEP_AWAKE=false`, mostly asleep | ≈ 0.5–4.5 |
| Gotenberg / step-ca containers | minutes per month, on demand | < 0.5 |
| Queues / DO / Hyperdrive / R2 / egress | far below included amounts (R2 10 GB free) | ≈ 0 |
| **Cloudflare subtotal** | | **≈ 13–18** |
| PlanetScale PS-5 production | | 5 |
| PlanetScale PS-5 staging | separate database | 5 |
| **Total** | | **≈ 23–28** (≈ 20–23 with a 512 MiB production container and a sleeping staging) |

Today it's about $72–76. CPU pricing is the biggest uncertainty: if containers
were billed on provisioned vCPU rather than active CPU, ¼ vCPU 24/7 would add
about $13 per container **(verify)**.

---

## Risks

| Risk | Mitigation |
|---|---|
| **A database dump was committed to this public repository** (`backend/backups/cyberx_events_backup_20260131_205817.dump`, 272 distinct email addresses, in the initial commit). **Purged on 2026-11-28**: history rewritten with `git filter-repo` and force-pushed to all branches and tags; `.gitignore` now blocks dumps | Still open: GitHub keeps old commits reachable by SHA and through the 55 `refs/pull/*` refs until **GitHub Support** removes cached views and dereferences them; collaborators must re-clone (any old clone still has the file); decide whether the exposure needs a notice under the privacy policy. |
| Single container instance = single point of failure; deploys restart it | The maintenance page covers gaps; the 1-min health ping restarts it; SendGrid events still land via the queue. Measure the deploy gap on staging. |
| PS-5 single node: no failover | Daily backups + R2 copies; maintenance webhooks; PS-10 or HA if the downtime is unacceptable. |
| Containers is a newer product: limits, regions, image size (547 MB), custom instance types, CPU billing **(verify)** | Staging first; keep Render for 14 days. |
| Python/TypeScript ingest drift | Shared JSON vectors run in both suites; real-PG tests in CI. |
| Webhooks Worker fails closed (503) if a key is missing | Intended. SendGrid retries for up to 72 h **(verify)**, so a misconfiguration is recoverable. |
| One-shot invitation jobs and in-memory rate limits are lost on restart | Same as today. Phase 4 moves them out of the process. |
| `--forwarded-allow-ips '*'` | Container has no public ingress; documented in the entrypoint. |
| CPE PDFs and step-ca unavailable on Cloudflare until Phase 3 | Don't cut production over before `CloudflareSidecarManager` exists, or run CPE issuance from Render during the gap. |
| Plaintext session tokens in the DB (and readable by the read-only role) | Pre-existing. Recommend storing `sha256(token)` (small migration; the edge helper would hash too). |
| Failing Vitest now blocks Render staging deploys (it's part of "Run Tests") | Intended per the brief. Revert the job if it becomes noisy. |
| Deploy workflow edits `GIT_COMMIT` into the Dockerfile with `sed` | Wrangler doesn't expose build args in the config **(verify `image_vars`/build-arg support)**; replace the sed if it does. |
| Pre-existing PG-only test failures: 3 tests in `test_email_service.py` (`_log_email_event` with a nonexistent `user_id`) fail on Postgres (FK), pass on SQLite | CI runs pytest on SQLite. Fix the tests separately. |

## Out of scope: cipherbot

`cipherbot` (separate repo; discord.py gateway bot; Render worker + Render
Redis) moves to a Cloudflare container on the `lite` instance type, always on
(same `onActivityExpired` override), since a gateway bot needs a persistent
WebSocket. Redis (used for state/caching **(verify exact keys/usage in that repo)**)
is replaced by a SQLite-backed Durable Object exposing a small KV/TTL API over
RPC from a sidecar Worker that the bot calls over HTTP. It calls the portal's
`/api/bot/*` as today. The roster/verified-role reconciliation work stays on hold, per its own notes.

## Open questions

1. Hostnames: `webhooks[-staging].cyberxredteam.org` OK, or route `/api/webhooks/*` on the events hostname instead (only possible once that hostname is on the edge Worker)?
2. Staging always on (`KEEP_AWAKE=true`, about +$4/month) or sleeping?
3. PlanetScale: PgBouncer endpoint or direct for the container? Direct is simpler with a pool of 10. Does PS-5 have a connection limit lower than about 20 **(verify)**?
4. Is a dev-sized Postgres branch available and empty-able, to make staging cheaper **(verify)**?
5. Reminder hour: 15:00 UTC (10:00 EST / 07:00 PST). Do participants skew to another region?
6. Should Phase 1 (webhooks Worker + consumer writing to Supabase) go live before the rest? It needs no other Cloudflare piece.
7. Gotenberg/step-ca access path from the portal container (public sidecar Worker URL vs outbound interception).
