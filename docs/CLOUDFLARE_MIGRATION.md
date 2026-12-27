# Migration: Render + Supabase → Cloudflare + PlanetScale

Status: **complete.** Staging moved 2026-12-01/02, production portal (Phase C)
2026-12-02, production database (Phase D) 2026-12-03. Render and Supabase were
deleted on 2026-12-05. This document is kept as the design record and for its
runbooks (restore, database cutover). Sections written before the cutover
describe the plan as it was then.

Limits, prices and platform behaviour were checked against the vendors'
documentation on 2026-11-28; sources are in [Verified facts](#verified-facts-checked-2026-11-28).
The few points the docs don't settle are marked **(unconfirmed)**.

Contents: [Goals](#goals) · [Verified facts](#verified-facts-checked-2026-11-28) · [Architecture](#architecture) · [Component mapping](#component-mapping) ·
[Job inventory](#scheduled-job-inventory) · [Workflow inventory](#workflow-inventory) ·
[Phases](#phases-and-rollback) · [Database](#database-planetscale-postgres) · [Cutover checklist](#cutover-checklist) ·
[Cost model](#cost-model) · [Risks](#risks) · [Open questions](#open-questions)

---

## Goals

* Portal available 24/7 (today it runs on Render Starter and is suspended between events).
* About $20–25/month in total. Today: Render about $31 plus Supabase about $41–45.
* Fix webhook reliability. SendGrid events are currently lost when processing fails.
* No Python app logic, and no Fernet-encrypted data, at the edge. `ENCRYPTION_KEY` stays with the app.

## Verified facts (checked 2026-11-28)

From the vendors' documentation; quotes are short excerpts.

| Topic | Fact | Source |
|---|---|---|
| Containers policy | `default` scheduling policy deprecated; `durable_object` policy in public beta; policy immutable after creation | developers.cloudflare.com/containers/configuration/scheduling-policy/ |
| Containers library | "The `@cloudflare/containers` package is deprecated"; use `ctx.container.start()`, `getTcpPort()`, `setInactivityTimeout()` | …/containers/guides/migrate-to-durable-object-container-api/ |
| Instance types | lite (1/16 vCPU, 256 MiB, 2 GB), basic (¼, 1 GiB, 4 GB), standard-1…4; custom sizes via `{ vcpu, memoryMib, diskMb }`, minimum 1/16 vCPU, 256 MiB, 2 GB | …/containers/platform/limits/, …/containers/api/durable-object-container/ |
| Container pricing | memory $0.0000025/GiB-s, CPU $0.000020/vCPU-s, disk $0.00000007/GB-s; included 25 GiB-h, 375 vCPU-min, 200 GB-h; memory and disk on provisioned size, CPU on active use | …/containers/platform/pricing/; changelog 2025-11-21 |
| Running 24/7 | no maximum runtime, but hosts restart irregularly; inactivity timeout at most 6 h | …/containers/faq/, …/containers/configuration/scaling-and-routing/ |
| Placement | chosen from request routing and capacity; no regional constraints under `durable_object` | …/containers/concepts/placement/ |
| Container outbound | `interceptOutboundHttp()` with a `WorkerEntrypoint`; compatibility date ≥ 2025-11-17 | …/containers/configuration/outbound-traffic/ |
| Architecture | images should be `linux/amd64` | …/containers/concepts/architecture/ |
| Queues | 128 KB messages; `sendBatch` 100 messages or 256 KB; `delaySeconds` ≤ 24 h; up to 100 retries; retention ≤ 14 days (default 4 on Paid); DLQ messages kept 4 days without a consumer | …/queues/platform/limits/, …/queues/configuration/dead-letter-queues/ |
| Cron | 1,000 triggers per account; 15 min wall time per scheduled invocation | …/workers/platform/limits/ |
| Hyperdrive | included on Paid; 60 s max statement duration; up to 1,500 origin connections | …/hyperdrive/platform/limits/ |
| Rate limiting | `ratelimits` binding GA; period 10 or 60 s; approximate, per location | …/workers/runtime-apis/bindings/rate-limit/ |
| R2 | 10 GB-month, 1 M Class A, 10 M Class B free; prefix-scoped lifecycle rules | …/r2/pricing/, …/r2/buckets/object-lifecycles/ |
| PlanetScale sizes | PS-5: 1/16 vCPU, 512 MiB, $5 single node / $15 HA; PS-10 (arm64): 1/8 vCPU, 1 GiB, $10 / $30; 10 GB storage included | planetscale.com/pricing |
| PlanetScale PgBouncer | port 6432, transaction mode only | planetscale.com/docs/postgres/connecting/pgbouncer |
| PlanetScale branches | can start empty ("does not include schema or data"); dev branches from $5, billed for active time | planetscale.com/docs/postgres/branching |
| PlanetScale backups | every 12 h, kept 2 days by default; custom schedules; "Prevent backup deletion"; PITR from the oldest backup | planetscale.com/docs/postgres/backups |
| PlanetScale restore | new branch; passwords reset; roles and ownership kept; promotable | planetscale.com/docs/postgres/backups, …/connecting/roles |
| PlanetScale roles | default role is NOSUPERUSER with CREATEROLE; usernames carry a `.<branchid>` suffix | planetscale.com/docs/postgres/connecting/roles |
| PlanetScale versions / TLS | Postgres 17 and 18 (18 default); TLS required; `sslrootcert=system` | planetscale.com/docs/postgres/cluster-configuration/versions, …/connecting |
| PlanetScale maintenance | weekly 2 h window; single node restarts "usually for under a minute" | planetscale.com/docs/postgres/cluster-configuration/maintenance-windows |
| Supabase | default Postgres 17 | supabase.com changelog |
| SendGrid | retries non-2xx "for up to 24 hours"; batches post every ~30 s or at 768 KB; ECDSA over timestamp + raw body | twilio.com/docs/sendgrid/…/getting-started-event-webhook(-security-features) |
| GitHub | required reviewers available for public repos on Free; no events "when more than three tags are pushed at once" | docs.github.com …/deployments-and-environments, …/events-that-trigger-workflows |

Still not documented anywhere we found: PS-5's `max_connections` (read it in
the dashboard), whether extensions survive a restore, the exact token
permission `wrangler deploy` needs for Containers, and Cloudflare egress
ranges usable for PlanetScale IP restrictions.

---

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
    container[[Portal container<br/>FastAPI · 1 instance · 24/7<br/>durable_object policy]]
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
* **Containers use the `durable_object` scheduling policy.** Cloudflare
  deprecated the `default` policy and the `@cloudflare/containers` package in
  November 2026, and an application's policy can't be changed after it's
  created, so this matters before the first deploy. Under this policy the
  platform doesn't roll out images or wait for ports. The portal Worker's
  `src/supervisor.ts` does it: it waits for `/health` before forwarding,
  restarts the container when a deploy changes its image or environment, and
  keeps it awake with the 1-minute cron (inactivity timeout at most 6 h).

---

## Component mapping

| Today (Render / Supabase) | Target (Cloudflare / PlanetScale) | Where |
|---|---|---|
| Render web service (Starter, Python runtime, suspended between events) | Portal container from `backend/Dockerfile`, 1 instance, always on (6 h inactivity timeout re-armed by a 1-min ping) | `backend/Dockerfile`, `cloudflare/workers/portal` |
| Render TLS + custom domain | Edge Worker custom domain on `events.cyberxredteam.org` | `cloudflare/workers/edge` |
| Static files served by FastAPI | Workers Static Assets (`frontend/static`, 20 KB), falling back to the app | edge |
| R2 presigned URLs (boto3) | `/dl/{key}?exp&sig`: HMAC-signed, served from the R2 binding (`DOWNLOAD_LINK_MODE=edge`) | `download_service.py`, `edge/src/downloads.ts` |
| In-app login limiter only | Plus Workers Rate Limiting at the edge (10/min per IP+path; GA, approximate, per Cloudflare location) | edge |
| Render "service unavailable" page | Maintenance page when the container is unreachable or `MAINTENANCE_MODE=true` | `edge/src/maintenance.ts` |
| `POST /api/webhooks/sendgrid` (per-event commits, 200 on error) | Webhooks Worker → Queue → consumer, one transaction per message, retries + DLQ | `workers/webhooks`, `workers/queue-consumer` |
| Amazon SES events (new) | SNS HTTPS subscription → `POST /api/webhooks/ses` on the webhooks Worker (SNS signature v2, topic allowlist) → Queue (`kind: "ses"`, already in the SendGrid event shape) → same ingest | `packages/shared/src/ses.ts`, `workers/webhooks` |
| `POST /api/webhooks/keycloak` | Webhooks Worker → Queue → consumer → `/api/internal/webhooks/keycloak` | same |
| APScheduler (2 schedulers) | Cron Trigger every minute → DO lease lock → `/api/internal/jobs/{name}`; `SCHEDULER_MODE=external` | `workers/cron`, `app/api/routes/internal.py` |
| Gotenberg `pserv` (scaled/suspended via Render API) | Gotenberg container that sleeps when idle **(Phase 3)** | `app/services/sidecar_manager.py` (`CloudflareSidecarManager` stub) |
| step-ca `pserv` per CA chain (created via Render API) | Named step-ca container per chain **(Phase 3)** | same |
| `alembic upgrade head` at start | Deploy step with the migration role (`RUN_MIGRATIONS_ON_START=false`) | `deploy-cloudflare-*.yml`, `docker-entrypoint.sh` |
| Supabase Pro (prod + staging) | PlanetScale Postgres: PS-5 production + an empty dev branch (or second PS-5) for staging | [Database](#database-planetscale-postgres) |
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

1. Provision PlanetScale (see [Database](#database-planetscale-postgres)), create roles, run `scripts/db/apply_roles.sh`.
2. Deploy staging via `deploy-cloudflare-staging.yml`; test through the `workers.dev` edge URL.
3. Sidecars are implemented (see [Sidecars](#sidecars)); verify CPE issuance and one step-ca chain on the first staging deploy.
4. Cutover (separate PR), following the [checklist](#cutover-checklist).

Rollback: switch the edge Worker's route off (or set DNS back to Render),
resume the Render service, and set `DATABASE_URL` back. If writes already
happened on PlanetScale, dump them back with the same script, swapping source
and target. Keep Supabase and Render for **14 days** after cutover.

### Phase C runbook: production portal to Cloudflare (database stays on Supabase)

Same steps as the staging cutover (2026-12-01). Deploy the **same release tag** that Render
production runs, so only the platform changes. The config this needs is in the repo from
v1.8.1: portal `SCHEDULER_MODE=external` and `DB_SSL_MODE=require` (Supabase); edge on
`cyberx-tools` with workers.dev on; cron bound to the portal with its scheduler off.

**Before the switch**
- A2. Portal Worker secrets: copy Render production's environment (`wrangler secret put … --env production`).
  `DATABASE_URL` = Supabase production's **direct** connection (5432). New: `DOWNLOAD_SECRET`
  (same value on the edge Worker) and `INTERNAL_API_SECRET` (same value on the cron Worker).
- A3. GitHub environment `cloudflare-production`: secret `PLANETSCALE_MIGRATION_DATABASE_URL` = Supabase
  production; variable `DB_SSL_MODE=require`.

**Switch (about 30 minutes, quiet time)**

| # | Who | Step | Check |
|---|---|---|---|
| B1 | operator | `npm run deploy:production -- portal edge cron` from a clean checkout of the release tag | edge workers.dev `/health` shows the tag's commit; `/health/ready` 200 |
| B2 | operator | Smoke test via workers.dev: `/login` 200, CPE PDF (Gotenberg), an edge download link | |
| B3 | owner | Render → cyberx-event-mgmt-production → Settings → Custom Domains → delete `events.cyberxredteam.org` | |
| B4 | owner | Cloudflare DNS: delete the `events` CNAME (→ `cyberx-event-mgmt-production.onrender.com`, DNS only). Read the name twice: `staging.events` is no longer a DNS record, but check anyway. | |
| B5 | operator | Deploy edge with the custom domain (branch `feature/phase-c-switch`: route uncommented) | 1–2 min of TLS errors, then `/health` has no `rndr-id` header and shows the tag's commit; `/health/ready` 200 |
| B6 | owner | Suspend Render production (stops its APScheduler) | |
| B7 | operator | Deploy cron with `SCHEDULER_ENABLED=true` (same branch) | `external-cron` row in `scheduler_status`, jobs `ok` |
| B8 | owner | Log in as admin and as a participant; event page; email queue | |
| B9 | operator | Merge `feature/phase-c-switch`: route and scheduler on in config, production workflow on `v*` tags (with approval), remove `deploy-production.yml` (Render) and `deploy.yml` | after B5, or tagging would deploy too early |

No double-running jobs: the Cloudflare portal runs no periodic jobs until B7, and Render's stop at B6.
Downtime: only the 1–2 minutes of certificate issuance at B5, for clients that already resolve to
Cloudflare; until B6 the rest still reach Render.

Rollback (database untouched, about 5 minutes): remove the edge custom domain; deploy cron with
`SCHEDULER_ENABLED=false`; resume Render production; re-add the CNAME (DNS only) and the Render custom domain.
Afterwards: keep Render production suspended for 14 days, then delete it and its Gotenberg/step-ca services.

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
exercised locally. Plan: staging uses a custom ¼ vCPU / 512 MiB / 2 GB instance
(`PORTAL_INSTANCE=custom:0.25:512:2000`, passed to `ctx.container.start()`;
platform minimums are 1/16 vCPU, 256 MiB, 2 GB). Production starts on `basic`
(¼ vCPU, 1 GiB, 4 GB) until a staging bulk-issue run of about 200 certificates
stays under 350 MiB. Then switch production to 512 MiB.

**Measured on staging (2026-12-06, 512 MiB instance):** a bulk issue of 199
certificates (Gotenberg + signature overlay + R2) took 343 s and peaked at
**272.5 MiB** (`VmHWM`, logged by the bulk job every 25 certificates). Memory was
265 MiB after the first 25 and grew only 7 MiB over the rest, so no leak.
Production moved to `custom:0.25:512:2000` in v1.13.0.

The same run showed that a request open for more than about 90 s is cut off between
the portal Worker and the container ("Container port connection closed
unexpectedly"; the edge answers 503) while the handler keeps running. Long admin
operations therefore run as background jobs that the page polls: event archive
(`archive_jobs`) and bulk CPE issue / PDF regeneration (`cpe_jobs`).

Images must be `linux/amd64`. CI runners build that natively; when deploying
from an Apple-silicon Mac, set `DOCKER_DEFAULT_PLATFORM=linux/amd64`. The image
(547 MB) is well under the limit, which equals the instance's disk (2 GB minimum).

Deploys: `wrangler deploy` activates the Worker before it processes the
container configuration, and the two steps aren't transactional. With one
instance, a deploy means a restart: the supervisor destroys the old container
and starts the new one, so expect a gap of the cold start (Cloudflare quotes
about 1–3 s for the platform) plus the app's own startup (about 5–10 s
locally). The edge Worker shows the maintenance page during the gap. Hosts are
also restarted on an irregular cadence; Cloudflare guarantees no minimum
runtime, and the 1-minute keep-alive brings the container back.

## Sidecars

Implemented in the portal Worker (`cloudflare/workers/portal/src/sidecars.ts`,
`index.ts`) and `CloudflareSidecarManager` (`backend/app/services/sidecar_manager.py`).
Render keeps using `RenderSidecarManager`; only the Cloudflare portal config sets
`SIDECAR_PROVIDER=cloudflare`.

```
portal container --http://gotenberg.cyberx.internal-------------+
                 --http://cyberx-stepca-<x>.cyberx.internal-----+  outbound interception
                 --http://sidecars.cyberx.internal (control)----+  (same machine, not the internet)
                                       v
                        SidecarRouter (WorkerEntrypoint)
                         |- GotenbergContainer   one instance, basic, sleeps after 10 idle min
                         |- StepCAContainer      one per CA chain, lite, sleeps after 30 idle min
                         '- control API          create / status / stop / delete a step-ca
```

* The portal Durable Object registers `*.cyberx.internal` with
  `ctx.container.interceptOutboundHttp()` before every start (intercepts
  reset with each start). Default port 80 only, so sidecar URLs have no port.
* Sidecar containers start on first request, wait for `/health`, and have
  **no internet access** (`enableInternet: false`).
* **CPE PDFs without a container (staging, from 2026-12-27).** With
  `PDF_CONVERTER=worker`, requests to `gotenberg.cyberx.internal` go to the
  `CONVERTER` service binding: a Worker without a public address that answers
  Gotenberg's `/health` and `/forms/libreoffice/convert`, with no cold start. It
  isn't part of this repo and must be deployed before the portal, in the same
  Cloudflare account. The Python code is the same for both. It is stricter than
  LibreOffice: Chinese, Japanese, Korean, Arabic, Hebrew and Hindi names and
  emoji are refused (HTTP 422), and the certificate is then issued without a
  PDF. Set `PDF_CONVERTER` to `container` and deploy the portal to go back.
  Production uses Gotenberg.
* **step-ca** only speaks HTTPS. It listens on 10000 (the app derives the JWT
  audience port from a portless URL as 10000), and a `socat` relay inside the
  image (started only when `STEPCA_PLAIN_PROXY_PORT` is set, i.e. never on
  Render) turns the Worker's plain HTTP into TLS on localhost. Verified
  locally: the app's `sign_certificate()` signed a certificate through the
  relay with a throwaway CA.
* step-ca's CA material arrives once through the control API and is kept in
  that chain's Durable Object storage (encrypted at rest), as Render kept it
  in service env vars. New material restarts the container.
* `ca_chains.render_service_id` keeps its name and holds `cyberx-stepca-<slug>`.

**Not yet verified:** interception itself (it only exists on Cloudflare's
runtime). First staging deploy of the portal: issue one CPE certificate and
initialize/sign with one test CA chain.

## Amazon SES (planned, before the next event)

Status 2026-11-30: planning only; nothing created in AWS yet. Guidance level
for AWS work is **high** (explain each step, flag trade-offs).

What we know (read-only checks, 2026-11-30):

| Item | State |
|---|---|
| AWS project | 066523631965, **paid** plan, selected Region **us-east-2** (confirmed) |
| SES in us-east-2 | Sandbox (verified recipients only; 200/day, 1/s), sending enabled, healthy, no production-access request yet |
| SES identities | none |
| Account suppression list | on for bounces and complaints (keep it) |
| DNS for `cyberxredteam.org` | Cloudflare, so SES records are added in the Cloudflare dashboard, not Route 53 |

Proposed (to confirm before the first change):

| Setting | Proposal |
|---|---|
| Domain identity | `cyberxredteam.org` (Easy DKIM: 3 CNAMEs; coexists with SendGrid's records) |
| Custom MAIL FROM | `bounce.cyberxredteam.org` (1 MX + 1 SPF TXT; check the name is free in Cloudflare) |
| DMARC | add `_dmarc` only if none exists |
| From address | same as SendGrid today (`noreply@cyberxredteam.org` per the examples); consider a monitored `events@` |

Order of work:
1. Create the domain identity; add all DNS records in Cloudflare in one batch;
   wait for DKIM and MAIL FROM `SUCCESS` and `VerifiedForSendingStatus: true`.
2. Request production access (explicit consent first; opens an AWS review,
   usually answered within a day). Start early.
3. App branch: an `EmailProvider` interface (SendGrid / SES) selected by a
   setting; SES events via a configuration set to SNS (HTTPS) into the
   existing webhooks Worker (SNS signature check), queue and consumer, mapped
   onto the same `email_status` rules.
4. Credentials for the app (runs outside AWS): least-privilege access key
   limited to `ses:SendEmail` on the identity with a `ses:FromAddress`
   condition, stored as a secret and rotated; IAM Roles Anywhere is the
   heavier, keyless alternative. Decide at step 4.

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
  enforces pacing by setting `delaySeconds` (max 24 h) and keeps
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

* **Production:** PS-5 single node ($5/month: 1/16 vCPU, 512 MiB RAM, 10 GB
  storage included) in AWS **us-east-1**, Postgres 18. The DB is about 30 MB, so
  memory is fine, but 1/16 vCPU is small: if Insights shows CPU pressure during
  events (bulk email, retention deletes), move to PS-10 (1/8 vCPU, 1 GiB, $10).
* **Placement caveat:** under the `durable_object` policy Cloudflare picks the
  container's location from request routing and capacity; there are no
  location hints or region constraints. With mostly North American users it
  should land in North America, but measure query latency on staging before
  cutover. If it lands far from us-east-1, every query pays the round trip.
* **Staging:** recommended: an **empty development branch** of the production
  database. PlanetScale can create a branch "without schema or data", so no
  production personal data reaches staging. It runs on a single-node `PS-DEV`
  that "begins at $5/month" and is billed for active time, so it may cost less
  than a second PS-5. The alternative is a separate PS-5 database ($5/month),
  which keeps staging credentials and settings fully apart. Either way, run
  `scripts/db/apply_roles.sh` on it and point `STAGING_DATABASE_URL` at it.
* Single node means no HA: each production branch has a **weekly two-hour
  maintenance window**, and without replicas Postgres is unavailable while it
  restarts, "usually for under a minute". HA (primary + 2 replicas) is $15/month
  for PS-5. Development branches have no window.

### Connections

| Client | Path | Settings |
|---|---|---|
| Portal container | direct `:5432` | `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=3` (8 max; two containers overlapping in a deploy + Hyperdrive 5 stay under the 25-connection limit), `DB_POOL_RECYCLE_SECONDS=1800`, `DB_SSL_MODE=verify-full`, `DB_APPLICATION_NAME=cyberx-portal-<env>` (set in `portal/wrangler.jsonc`) |
| If using PlanetScale's PgBouncer `:6432` | | transaction pooling only (`default_pool_size` 20, `max_client_conn` 100); add `DB_PGBOUNCER_MODE=true`. Temp tables, `LISTEN/NOTIFY`, session advisory locks and session-level `SET` don't work there; the app uses none of them. Run DDL and `pg_dump` over 5432. |
| Queue consumer / edge | Hyperdrive | postgres.js `max: 5`, `fetch_types: false`. Hyperdrive does its own pooling. |
| CI migrations | direct | migrator role, NullPool |

PlanetScale doesn't publish `max_connections` per size; read it from the
branch's Parameters tab (or `pscale branch parameters list`) before cutover.
The old 85-connection ceiling would almost certainly exceed it; the new
settings use at most 10 from the container, plus Hyperdrive's pool.

PlanetScale connection strings look like
`postgresql://cyberx_app.<branchid>:…@<host>:5432/postgres?sslmode=verify-full&sslrootcert=system&sslnegotiation=direct`.
The app handles all three TLS options (`sslrootcert=system` = OS trust store,
`sslnegotiation=direct` = asyncpg `direct_tls`). Role usernames carry the
`.<branchid>` suffix. IP restrictions exist (IPv4 CIDR rules), but Cloudflare
containers and Hyperdrive don't have fixed egress addresses, so rely on TLS and
strong per-role passwords instead **(unconfirmed whether Cloudflare publishes egress ranges usable here)**.

### Roles (least privilege)

Created in the PlanetScale dashboard or with `pscale role create` (the default
`postgres` role is used only by admins), then granted by
`scripts/db/apply_roles.sh`. PlanetScale's default role is **not a superuser**
(`NOSUPERUSER CREATEDB CREATEROLE`, plus `pg_read_all_data`/`pg_write_all_data`),
so it can't grant on tables the migrator owns. `roles.sql` therefore runs in two
parts: an admin part (schema and database grants, role settings) as the default
role, then an owner part as the migrator (table grants and default privileges).

| Role | Used by | Privileges |
|---|---|---|
| `cyberx_migrator` | CI `alembic upgrade head`, `pg_restore` during import, `reset-staging-db` | Owns all objects; `CREATE` on `public` |
| `cyberx_app` | portal container, queue consumer (Hyperdrive) | `SELECT/INSERT/UPDATE/DELETE` + sequence usage; no DDL, no TRUNCATE; `statement_timeout=120s`, `idle_in_transaction_session_timeout=120s` |
| `cyberx_readonly` | nightly backup, edge session checks, reporting | `SELECT` only, `default_transaction_read_only=on` |

**Creating the roles on a branch (as done for staging, 2026-12-01):**

```
pscale role create cyberx <branch> cyberx_admin_tmp --inherited-roles postgres --ttl 3h
pscale role create cyberx <branch> cyberx_migrator     # no inherited roles
pscale role create cyberx <branch> cyberx_app          # no inherited roles
pscale role create cyberx <branch> cyberx_readonly     # no inherited roles
```

* The name is only a dashboard label. The login is `pscale_api_<id>.<branchid>`,
  and the role name inside Postgres is `pscale_api_<id>` (no suffix): pass that
  as `APP_ROLE` / `MIGRATOR_ROLE` / `READONLY_ROLE`.
* Never give `cyberx_app` or `cyberx_readonly` an inherited role:
  `pg_write_all_data` or `postgres` would bypass the grants below.
* The admin can't `ALTER ROLE … SET` on these roles: PlanetScale creates them
  with its own account, so the admin has no ADMIN option (Postgres 16+). Pass
  `APP_DATABASE_URL` and `READONLY_DATABASE_URL` too, and `apply_roles.sh` runs a
  "self" part in which each role sets its own defaults.
* Running `psql` from the `postgres:18` image: it has no CA bundle, so
  `sslrootcert=system` fails. Mount one: `-v /etc/ssl/cert.pem:/host-ca.pem:ro -e SSL_CERT_FILE=/host-ca.pem`.
* `max_connections` is **25** on the PS-DEV staging branch. Budget: portal 10
  (pool 5 + overflow 5) + Hyperdrive (set `--origin-connection-limit 5`) + CI
  migrations and backups. Check `main` again after creating its roles.

Verified on the staging branch: the app role can insert and update but can't
create, truncate or drop tables; the read-only role can select but can't write
even with `default_transaction_read_only` turned off; tables the migrator
creates later get the grants automatically.

Default privileges mean tables that future migrations create are covered
automatically. Tested on Postgres 18 with a non-superuser admin set up like
PlanetScale's: the app role can write rows but can't create tables or
truncate, the read-only role can't write, default privileges apply to new
tables, and Alembic runs as the migrator.

Recommended after go-live: enable **`pg_strict`** for `cyberx_app` (blocks
`UPDATE`/`DELETE` without `WHERE`). Each setting is `off`, `warn` or `on`, and
applies to new connections, e.g.
`ALTER ROLE "cyberx_app.<branchid>" SET pg_strict.require_where_on_update = 'warn';`.
Run it in `warn` on staging first.

### Backups

PlanetScale default: a backup every 12 hours, kept 2 days. PITR covers
"between your oldest backup and 5 minutes prior to the current time", because
WAL is kept as long as the oldest backup. Configure:

1. **Daily custom schedule, 30-day retention.** Database → Backups → add a
   schedule (daily, keep 30 days) for production; staging can keep the default.
   Because PITR follows the oldest backup, this widens it to about 30 days.
2. **Event snapshots.** Before and after each event, take a manual backup
   with **"Prevent backup deletion"** on. Name them `pre-event-<year>` and
   `post-event-<year>`. Also run `db-backup-to-r2.yml` with `label=pre-event-<year>`
   (or `post-event-<year>`). That lands under `snapshots/` in R2 and is kept until deleted by hand.
3. **Off-provider nightly.** `db-backup-to-r2.yml` runs `pg_dump` as `cyberx_readonly` →
   AES-256 → R2 bucket `cyberx-db-backups` (separate from the app bucket, with an
   API token scoped to it only). R2 lifecycle rule: delete `*/nightly/` after 35
   days (lifecycle rules can be scoped by prefix). About 30 MB × 35 ≈ 1 GB,
   within R2's free 10 GB-month.
4. **Restore drill** once before cutover (done on staging 2026-12-02: ~2 minutes) and once a year: restore a backup to a new branch, run the
   steps below, and time them.

### Restore runbook

A PlanetScale backup restores to a **new branch**. Roles and object ownership
carry over, but **role passwords are reset**. Whether extensions carry over
isn't documented; the app uses none.

Drilled on staging 2026-12-02 (point-in-time restore to a minute 25 minutes
earlier): **about 2 minutes end to end** (restore 72 s, roles 2 s, checks 10 s) for a 31 MB database.

1. Restore to a new branch: `pscale branch create cyberx restore-YYYYMMDD --from <branch> --restore-point <UTC time>`
   (point in time, at least 5 minutes ago), or `--restore <backup id>`. It comes up as a **production**
   branch on PS-10 single node (weekly maintenance window; resize down if it stays).
2. **Delete every `cyberx_admin_tmp*` role on the new branch** (`pscale role list`, then `pscale role delete … --force`).
   A restore brings roles back **without their expiry**, so a temporary admin would live forever.
3. Reset the passwords: `pscale role reset cyberx <new branch> <role id> --force` for `cyberx_app`,
   `cyberx_migrator` and `cyberx_readonly`. Logins keep the same `pscale_api_<id>` name with the new branch's suffix.
   Grants, default privileges and role settings survive the restore: **`apply_roles.sh` is not needed** (verified).
4. Check: `select version_num from alembic_version;`, row counts per table, and the newest
   `scheduler_status.last_heartbeat` (should be just before the restore point).
5. Repoint the apps. `wrangler secret put DATABASE_URL --env production` (portal Worker), update both Hyperdrive configs
   (`wrangler hyperdrive update <id> --connection-string=…`), and update the GitHub secrets
   `PLANETSCALE_MIGRATION_DATABASE_URL` and `BACKUP_DATABASE_URL`. Then redeploy the portal so the container restarts.
6. Optionally promote the branch to production ("Restored branches can be promoted to production"), or keep using it under its new name.

From an R2 dump: download it, run `openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:BACKUP_PASSPHRASE -in X.dump.enc -out X.dump`,
then `scripts/db/migrate_supabase_to_planetscale.sh restore` with `WORK_DIR` containing `supabase-final.dump`, against an empty branch.

### Database cutover runbook (Supabase → PlanetScale)

Rehearsed on staging 2026-12-02 (copy of a 31 MB database: 17 s). Production (Phase D) runs
the same steps; the slow part is the portal container restart (up to about 7 minutes), so
budget **15–20 minutes** of maintenance page.

**Prep (no downtime)**
- P1. Roles on the target branch (`pscale role create`, no inherited roles), `apply_roles.sh` with
  `APP_DATABASE_URL`/`READONLY_DATABASE_URL` (self part), privilege tests, `max_connections` (25 on PS-5).
  The target must stay **empty** (the copy script refuses otherwise).
- P2. Config branch with the portal's `DB_SSL_MODE=verify-full` (`feature/phase-d`), merged after the switch.
- P3. Clean checkouts of the release tag (maintenance and cron toggles) and of the config branch
  (portal), with `npm ci`: `scripts/deploy.sh` refuses uncommitted changes.

**Window**

| # | Step | Check |
|---|---|---|
| D1 | Maintenance on: `npm run deploy:production -- edge -- --var MAINTENANCE_MODE:true` (tag checkout) | 503 page; `/health` still answers |
| D2 | Cron off: `npm run deploy:production -- cron -- --var SCHEDULER_ENABLED:false`; wait 60 s (two-pass jobs take 30 s) | no new `external-cron` runs |
| D3 | Fresh temporary admin on the target (`pscale role create … --inherited-roles postgres --ttl 2h`) | |
| D4 | Copy: `migrate_supabase_to_planetscale.sh all` in `postgres:18` (mount a CA bundle: `-v /etc/ssl/cert.pem:/host-ca.pem:ro -e SSL_CERT_FILE=/host-ca.pem`), `SOURCE_DATABASE_URL` = Supabase direct, plus `PGSSLMODE=require` for the Supabase side | row counts match on every table, `alembic_version` matches, sequences ok |
| D5 | Portal: `wrangler secret put DATABASE_URL --env production` = target **app** role URL; `npm run deploy:production -- portal` from the config branch | `/health` `"database":"ok"` (passes through maintenance); `cyberx-portal-production` connections on the target; heartbeat writing there |
| D6 | GitHub `cloudflare-production`: secret `PLANETSCALE_MIGRATION_DATABASE_URL` = target **migrator**; variable `DB_SSL_MODE=verify-full` | |
| D7 | Cron on: `npm run deploy:production -- cron` (tag checkout) | `external-cron` row on the target, jobs `ok` |
| D8 | Maintenance off: `npm run deploy:production -- edge` (tag checkout) | `/health/ready` 200, `/login` 200 |
| D9 | Owner checks: log in, look around; SendGrid retries the events refused during maintenance | |
| D10 | Delete the local dump (`… cleanup`); merge the config branch and release, so tags carry `verify-full` | |

Writes during the window: maintenance blocks everything but `/health` (webhooks included).
SendGrid retries for up to a day; Keycloak events in the window may be lost. The portal's own
heartbeat keeps updating one existing row in the source (harmless: row counts don't change).

Rollback before D8 (nothing written to the target yet): `DATABASE_URL` back to Supabase, redeploy
the portal from the tag (`DB_SSL_MODE=require`), cron on, maintenance off. After D8 new writes are
on the target, so rolling back means copying them back: treat D8 as the point of no easy return.

Afterwards: keep the Supabase project untouched for 14 days (nothing connects to it), then delete it.
Nightly off-provider dumps to R2 (`db-backup-to-r2.yml`) are a follow-up; PlanetScale's daily
backups (30-day retention on production) and point-in-time recovery cover the gap.

Use the **Postgres 18** client tools: `pg_dump` must be at least as new as both servers, and Supabase defaults to 17 while PlanetScale defaults to 18. Check the Supabase project's version in its dashboard (Project Settings).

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
- [ ] PlanetScale: production PS-5 in us-east-1 plus staging (empty dev branch or second PS-5); roles `cyberx_app`, `cyberx_migrator`, `cyberx_readonly`; `scripts/db/apply_roles.sh`; daily 30-day backup schedule; IP restrictions or private connectivity as appropriate (private connectivity alone does not block public access); webhooks for `branch.anomaly`, `branch.out_of_memory`, `branch.start_maintenance`, `cluster.storage`.
- [x] GitHub environments `cloudflare-staging` (branch `staging`) and `cloudflare-production` (`main` and `v*` tags, **required reviewer**, token + account ID set; add `PLANETSCALE_MIGRATION_DATABASE_URL` and `CLOUDFLARE_EDGE_URL` at cutover).
- [ ] GitHub environments `db-backup-staging`, `db-backup-production`.

**Secrets added**
- [ ] `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`. Start from the **Edit Cloudflare Workers** token template, then add account-level **Containers Edit** and zone-level **Workers Routes Edit** for `cyberxredteam.org` (routes and custom domains). Binding existing queues, Hyperdrive configs and buckets needs no extra permission; creating them from CI would need **Queues Edit**, **Hyperdrive Edit** and **Workers R2 Storage Edit**. Which of Containers Edit and Cloudchamber Edit `wrangler deploy` needs isn't documented **(unconfirmed)**: if a deploy fails with a permissions error, add Cloudchamber Edit.
- [ ] `PLANETSCALE_MIGRATION_DATABASE_URL` (migrator role) per env
- [ ] App role URL: **not** a GitHub secret. It's a portal Worker secret (`DATABASE_URL`) and in Hyperdrive.
- [ ] `BACKUP_DATABASE_URL` (readonly role), `BACKUP_PASSPHRASE`, `R2_BACKUP_ACCESS_KEY_ID`, `R2_BACKUP_SECRET_ACCESS_KEY`; var `R2_BACKUP_BUCKET`; var `CLOUDFLARE_EDGE_URL`
- [ ] `STAGING_DATABASE_URL` → PlanetScale staging **migrator** URL (reset/seed run DDL; default privileges keep the app role working after a reset). These workflows need no other change.

**Traffic**
- [ ] Move `[staging.]events.cyberxredteam.org` to the edge Worker, in this order (learned on the staging cutover, 2026-12-01):
  1. Note the Render CNAME for rollback (staging: `cyberx-event-mgmt-staging.onrender.com`, production: `cyberx-event-mgmt-production.onrender.com`, both **DNS only**).
  2. **Render → the service → Settings → Custom Domains → delete the hostname.** Render serves custom domains through its own Cloudflare for SaaS zone; that claim wins over our Worker custom domain even after the DNS record is gone (requests keep returning Render's `rndr-id` header and never reach the Worker).
  3. Delete the DNS record. Check the name in full: `events` (production) and `staging.events` sit next to each other in the dashboard list, and production was deleted by mistake once.
  4. `wrangler deploy --env <env>` in `workers/edge` (the route is already in the config). It fails with code 100117 while any DNS record for the hostname exists.
  5. Expect about 1–2 minutes of TLS errors while the certificate is issued; then `/health` returns the Cloudflare portal's commit with no `rndr-id` header.
  - Rollback: remove the Worker custom domain, re-add the CNAME (DNS only) and the Render custom domain.
- [ ] SendGrid Event Webhook and the Keycloak plugin → webhooks Worker hostname (if not done in Phase 1).
- [ ] Event VMs: cloud-init download links switch automatically with `DOWNLOAD_LINK_MODE=edge`. Links in VMs that are already running keep working until they expire.

**Workflows**
- [x] Remove `deploy-staging.yml` (Render staging; done 2026-12-02).
- [ ] Remove `deploy-production.yml` (Render) and `deploy.yml` (legacy SSH; manual-only, marked disabled, unused) at the production cutover.
- [x] `deploy-cloudflare-staging.yml` runs on every push to `staging` (its own test job gates the deploy; `test.yml` no longer runs on push, so the suite runs once). A `workflow_run` trigger would only fire from a file on `main`. Environment `cloudflare-staging` (staging branch only): `CLOUDFLARE_API_TOKEN` (account token), `CLOUDFLARE_ACCOUNT_ID`, `PLANETSCALE_MIGRATION_DATABASE_URL`, var `CLOUDFLARE_EDGE_URL`.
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

**Service bindings (Phase 3 cutover)**
- [ ] Once `cyberx-portal-<env>` exists, add the `PORTAL` service binding back to the queue consumer and cron Worker configs (commented in their `wrangler.jsonc`), and delete `PORTAL_URL` there. A binding to a Worker that doesn't exist yet makes the deploy fail, so they stay commented until then.

---

## Cost model

Monthly, from Cloudflare's and PlanetScale's published prices (2026-11-28).
Container memory and disk are billed on the **provisioned** size while
running; CPU is billed on **active** use only (since November 2025). Figures
assume 730 hours and about 10 % CPU use of the allocated vCPU.

| Item | Assumption | $/month |
|---|---|---|
| Workers Paid plan | Covers Workers, Queues (1 M ops), Durable Objects (incl. the container's), Cron, Hyperdrive, Static Assets at this scale | 5.00 |
| Portal container, production, `basic` (¼ vCPU, 1 GiB, 4 GB) 24/7 | memory 6.35 + CPU 0.86 + disk 0.69, after the included 25 GiB-h / 375 vCPU-min / 200 GB-h | 7.89 |
| …same at custom ¼ vCPU / 512 MiB / 2 GB | memory 3.06 + CPU 0.86 + disk 0.32 | 4.24 |
| Portal container, staging, 512 MiB | 24/7: 4.24 (but the included allowances are shared with production, so a little more); `KEEP_AWAKE=false`: mostly asleep | ≈ 0.5–5 |
| Gotenberg / step-ca containers | minutes per month, on demand | < 0.5 |
| Queues / DO / Hyperdrive / R2 / egress | far below included amounts (R2 10 GB-month free, egress 1 TB in North America) | ≈ 0 |
| **Cloudflare subtotal** | | **≈ 10–18** |
| PlanetScale PS-5 production (single node) | | 5 |
| PlanetScale staging | empty dev branch ("from $5", billed for active time) or a second PS-5 | ≤ 5 |
| **Total** | | **≈ 19–28** |

Today it's about $72–76. The likeliest increases are PS-10 for production
($10 instead of $5) and keeping production on `basic` instead of 512 MiB.

## Risks

| Risk | Mitigation |
|---|---|
| **A database dump was committed to this public repository** (`backend/backups/cyberx_events_backup_20260131_205817.dump`, 272 distinct email addresses, in the initial commit). **Purged on 2026-11-28**: history rewritten with `git filter-repo` and force-pushed to all branches and tags; `.gitignore` now blocks dumps | Still open: GitHub keeps old commits reachable by SHA and through the 55 `refs/pull/*` refs until **GitHub Support** removes cached views and dereferences them; collaborators must re-clone (any old clone still has the file); decide whether the exposure needs a notice under the privacy policy. |
| Single container instance = single point of failure; deploys restart it | The maintenance page covers gaps; the 1-min health ping restarts it; SendGrid events still land via the queue. Measure the deploy gap on staging. |
| PS-5 single node: no failover | Daily backups + R2 copies; maintenance webhooks; PS-10 or HA if the downtime is unacceptable. |
| Containers is a newer product, and its recommended API changed in November 2026 (the `durable_object` policy is in public beta) | Staging first; keep Render for 14 days. Watch the Containers changelog before cutover. |
| No placement control under the `durable_object` policy; the container may run far from the database | Measure query latency on staging; mostly North American traffic should keep it in North America. |
| A SendGrid batch split across several queue messages is re-sent whole if a later send fails | Events with an `sg_event_id` are deduplicated by the unique index; SendGrid includes one on every event, so only an event without it could be stored twice. A single `sendBatch` can't hold a full 768 KB SendGrid post (256 KB cap). Accepted. |
| Status updates run one `UPDATE` per user while their rows are locked | Batches here touch tens of users. Replace with one `UPDATE … FROM unnest(…)` in both implementations if batches grow. |
| Python/TypeScript ingest drift | Shared JSON vectors run in both suites; real-PG tests in CI. |
| Webhooks Worker fails closed (503) if a key is missing | Intended, but SendGrid retries each event for only **24 hours**, so a misconfiguration has to be fixed within a day or those events are lost. Smoke-test right after any key or secret change. |
| One-shot invitation jobs and in-memory rate limits are lost on restart | Same as today. Phase 4 moves them out of the process. |
| `--forwarded-allow-ips '*'` | Container has no public ingress; documented in the entrypoint. |
| CPE PDFs and step-ca unavailable on Cloudflare until Phase 3 | Don't cut production over before `CloudflareSidecarManager` exists, or run CPE issuance from Render during the gap. |
| Plaintext session tokens in the DB (and readable by the read-only role) | Pre-existing. Recommend storing `sha256(token)` (small migration; the edge helper would hash too). |
| Failing Vitest now blocks Render staging deploys (it's part of "Run Tests") | Intended per the brief. Revert the job if it becomes noisy. |
| A long job (e.g. `data_retention`) outlives the cron invocation (15 min wall time) | The portal keeps running the job; the Durable Object lease expires on its own; the next day's run starts normally. |
| Pre-existing PG-only test failures: 3 tests in `test_email_service.py` (`_log_email_event` with a nonexistent `user_id`) fail on Postgres (FK), pass on SQLite | CI runs pytest on SQLite. Fix the tests separately. |

## Out of scope: cipherbot

`cipherbot` (separate repo; discord.py gateway bot; Render worker + Render
Redis) moves to a Cloudflare container on the `lite` instance type, always on
(same supervisor pattern as the portal, kept awake by a keep-alive ping), since a gateway bot needs a persistent
WebSocket. Its Redis holds only the `pink:*` task feature: task hashes
(`pink:task:<id>`, 24 h expiry), an active-task set, a pending-task sorted set,
TOTP records, a portal-user hash and a counter. No pub/sub. That maps directly
onto a SQLite-backed Durable Object (tables plus an alarm for expiry), exposed
over RPC from a small Worker the bot calls over HTTP. It calls the portal's
`/api/bot/*` as today. The roster/verified-role reconciliation work stays on hold, per its own notes.

## Open questions

1. Hostnames: `webhooks[-staging].cyberxredteam.org` OK, or route `/api/webhooks/*` on the events hostname instead (only possible once that hostname is on the edge Worker)?
2. Staging always on (`KEEP_AWAKE=true`, about +$4/month) or sleeping?
3. PlanetScale: PgBouncer endpoint or direct for the container? Direct is simpler with a pool of 10; check PS-5's `max_connections` in the Parameters tab first.
4. Staging: empty dev branch of the production database (cheaper, same account and settings) or a separate PS-5 database (fully separate)?
5. Reminder hour: 15:00 UTC (10:00 EST / 07:00 PST). Do participants skew to another region?
6. Should Phase 1 (webhooks Worker + consumer writing to Supabase) go live before the rest? It needs no other Cloudflare piece.
7. Gotenberg/step-ca access path from the portal container (public sidecar Worker URL vs outbound interception).
