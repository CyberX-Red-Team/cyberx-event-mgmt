# Cloudflare Workers for the CyberX portal

Staging and production run on these Workers. Pushes to `staging` deploy
staging; `v*` tags deploy production after review (see
[CI_CD_SETUP.md](../CI_CD_SETUP.md)). Design and history:
[docs/CLOUDFLARE_MIGRATION.md](../docs/CLOUDFLARE_MIGRATION.md).

| Worker | Dir | Purpose |
|---|---|---|
| `cyberx-webhooks` | `workers/webhooks` | Verify SendGrid (ECDSA) / Keycloak (HMAC) webhooks and Amazon SES events via SNS (RSA-SHA256), enqueue, 200 |
| `cyberx-queue-consumer` | `workers/queue-consumer` | SendGrid → Postgres via Hyperdrive (one transaction per message); Keycloak → portal internal endpoint; retries + DLQ |
| `cyberx-cron` | `workers/cron` | Every minute: due jobs → DO lease lock → `POST /api/internal/jobs/{name}` |
| `cyberx-portal` | `workers/portal` | Hosts the FastAPI, Gotenberg and step-ca containers (Durable Object Container API: readiness, restart on new image/env, keep-alive); only Worker holding app secrets |
| `cyberx-edge` | `workers/edge` | Events hostname: proxy, `/dl/*` from R2, login rate limit, maintenance page |

Shared code: `packages/shared` (WebCrypto verification, SendGrid ingest
algorithm, queue message types). `packages/shared/test-vectors/*.json` are
also read by the backend's pytest suite, so the Python and TypeScript
implementations are held to the same cases.

## Commands

```sh
cd cloudflare
npm ci                 # uses .npmrc (legacy-peer-deps; npm 10 arborist bug)
npm run typecheck
npm run lint
npm test               # vitest; set TEST_PG_URL to also run pgStore against a
                       # real Postgres migrated to alembic head (TRUNCATES users/email_events)

cd workers/webhooks
npx wrangler dev                          # local, unsigned webhooks allowed
npx wrangler deploy --dry-run --env staging
```

### Phase 1 end-to-end (local, ~4 minutes, needs Docker)

```sh
PYTHON=/path/to/venv/bin/python cloudflare/e2e/run_phase1.sh
```

Starts Postgres 18 and the portal image, runs the webhooks Worker and queue
consumer together under `wrangler dev` (shared local queue, local Hyperdrive),
then signs and sends real SendGrid/Keycloak webhooks and checks the database:
storage and status rules, retry deduplication, signature/replay rejection, a
batch split across queue messages, Keycloak forwarding, and recovery from a
portal outage and a database outage. `PYTHON` needs the backend requirements.
It cleans up its containers and temporary `.dev.vars`.

Entry modules (`workers/*/src/index.ts`) export only the default handler and
Durable Object classes; workerd rejects any other named export.
`workers/entry-exports.test.ts` enforces this.

## Bindings and secrets

Every binding is declared per environment in each `wrangler.jsonc`
(bindings are not inherited by `env.*`). Placeholder ids are spelled
`REPLACE_WITH_…`; placeholder R2 bucket names are `cyberx-files-<env>`.

| Worker | Binding / var | Kind | Notes |
|---|---|---|---|
| webhooks | `WEBHOOK_EVENTS` | Queue producer | `cyberx-webhook-events-<env>` |
| webhooks | `SENDGRID_WEBHOOK_VERIFICATION_KEY` | secret | SendGrid dashboard → Event Webhook → Signature verification public key |
| webhooks | `KEYCLOAK_WEBHOOK_SECRET` | secret | Same value configured in the Keycloak events plugin |
| webhooks | `SES_TOPIC_ARN` | var | This environment's SNS topic (`cyberx-ses-events-<env>`); the only topic accepted. Unset → 503 |
| webhooks | `SES_ACCEPT_ENV` | var | Keep only SES events tagged `env=<this>` (backstop; each env has its own topic) |
| webhooks | `ALLOW_UNSIGNED_WEBHOOKS` | var | `"false"` in staging/production; fails closed (503) when a key is missing |
| queue-consumer | queue consumer | Queue | `max_batch_size` 10, `max_retries` 8, DLQ `cyberx-webhook-events-dlq-<env>` |
| queue-consumer | `DEAD_LETTERS` | Queue producer | same DLQ, for permanent (4xx) failures |
| queue-consumer | `HYPERDRIVE` | Hyperdrive | → PlanetScale **app** role |
| queue-consumer | `PORTAL` | Service binding | → the portal Worker |
| queue-consumer | `INTERNAL_API_SECRET` | secret | same value as the portal |
| queue-consumer | `SENDGRID_SINK` | var | `hyperdrive` (default) or `portal` |
| cron | `JOB_LOCK` | Durable Object (SQLite) | class `JobLock`, migration tag `v1` |
| cron | `PORTAL` / `PORTAL_URL`, `INTERNAL_API_SECRET` | as above | |
| cron | `SCHEDULER_ENABLED`, `PAUSE_EVENT_JOBS`, `REMINDER_HOUR_UTC`, `DISABLED_JOBS` | vars | enable only after the portal runs `SCHEDULER_MODE=external` |
| portal | `PORTAL_CONTAINER` | Container (durable_object policy) + DO | class `PortalContainer`, one instance named `portal`; image `images.base` |
| portal | `PDF_CONVERTER` | var | `worker` (needs the `CONVERTER` service binding) or `container` (Gotenberg, default) makes the CPE PDFs |
| portal | `PORTAL_INSTANCE`, `KEEP_AWAKE`, `GIT_COMMIT` | vars | size (`basic` or `custom:<vcpu>:<MiB>:<MB>`), always-on switch, commit set by `wrangler deploy --var` |
| portal | everything in `CONTAINER_ENV_KEYS` | secrets / vars | passed into the container; see `workers/portal/src/env.ts` |
| edge | `PORTAL` | Service binding | → `cyberx-portal-<env>` |
| edge | `DOWNLOADS` | R2 bucket | the existing `R2_BUCKET` |
| edge | `DOWNLOAD_SECRET` | secret | same value as the portal (`DOWNLOAD_LINK_MODE=edge`) |
| edge | `LOGIN_RATE_LIMITER` | Rate limiting | 10 / 60 s per IP + path |
| edge | `ASSETS` | Static assets | `frontend/static` |
| edge | `HYPERDRIVE` | Hyperdrive (optional) | read-only session checks (`src/session.ts`) |
| edge | `MAINTENANCE_MODE` | var | `"true"` serves the maintenance page |

Local secrets go in `workers/<name>/.dev.vars` (gitignored); see the
`.dev.vars.example` files.
