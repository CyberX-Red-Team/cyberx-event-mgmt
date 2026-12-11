# Environment Variables Reference

Complete reference for all environment variables used by the CyberX Event Management System.

## Service Architecture

The system consists of two services:
- **Web Service** - FastAPI web application (handles HTTP requests, admin UI, webhooks)
- **Worker Service** - Background scheduler (sends emails, reminders, Keycloak sync, cleanup tasks)

Both services share the same codebase and config. The **Web** and **Worker** columns below indicate which service uses each variable.

> **Note:** Settings are loaded once at startup via `@lru_cache`. Changes to environment variables require a restart to take effect.

---

## Database

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `DATABASE_URL` | Yes | Yes | Yes | - | PostgreSQL connection string. Supports both `postgresql://` and `postgresql+asyncpg://` prefixes (auto-converted). |

**Notes:**
- Production and staging use PlanetScale Postgres; TLS settings come from the URL (`sslmode`, `sslrootcert`, `sslnegotiation`) or `DB_SSL_MODE`
- URL-encode special characters in password (e.g., `@` becomes `%40`, `#` becomes `%23`)
- On Cloudflare it's a Worker secret (`wrangler secret put DATABASE_URL --env <env>`)

---

## Application Core

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `ENVIRONMENT` | Recommended | Yes | Yes | `development` | Environment name (`development`, `staging`, `production`). Controls version string format (staging appends git hash) and cookie security. |
| `SECRET_KEY` | Yes (web) | Yes | Yes | `""` | Secret key for session signing, CSRF tokens, and encryption fallback. Generate with `python -c "import secrets; print(secrets.token_urlsafe(64))"`. |
| `CSRF_SECRET_KEY` | No | Yes | No | `""` | Separate CSRF token signing key. Falls back to `SECRET_KEY` if empty. |
| `ENCRYPTION_KEY` | No | Yes | Yes | `""` | Fernet key for field-level encryption (e.g., password sync queue). Falls back to `SECRET_KEY` if empty. Generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. |
| `DEBUG` | No | Yes | No | `false` | Enables debug mode. When `false`, session cookies are set with `Secure` flag (HTTPS only). |
| `ALLOWED_HOSTS` | No | Yes | No | `localhost,127.0.0.1` | Comma-separated hostnames the app will respond to. |
| `CORS_ORIGINS` | No | Yes | No | `["http://localhost:3000", "http://localhost:8000"]` | Allowed CORS origins (JSON list). |
| `FRONTEND_URL` | No | Yes | Yes | `http://localhost:8000` | Base URL for links in emails (confirmation URLs, password reset links, etc.). |

---

## Admin User Bootstrapping

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `ADMIN_EMAIL` | No | Yes | No | `""` | If set, creates an admin user on startup (only if no admin users exist in DB). |
| `ADMIN_PASSWORD` | No | Yes | No | `""` | Password for the bootstrapped admin. Required if `ADMIN_EMAIL` is set. |
| `ADMIN_FIRST_NAME` | No | Yes | No | `Admin` | First name for the bootstrapped admin. |
| `ADMIN_LAST_NAME` | No | Yes | No | `User` | Last name for the bootstrapped admin. |

**Notes:**
- Only creates admin if **zero** admin users exist in the database
- Safe to leave configured permanently -- won't overwrite existing admins
- Useful for first deployment to a fresh database

---

## Email (SendGrid)

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `SENDGRID_API_KEY` | Yes | Yes | Yes | `""` | SendGrid API key for sending emails. |
| `SENDGRID_FROM_EMAIL` | Yes | Yes | Yes | `""` | Verified sender email address in SendGrid. |
| `SENDGRID_FROM_NAME` | No | Yes | Yes | `CyberX Red Team` | Display name for outbound emails. |
| `SENDGRID_SANDBOX_MODE` | No | Yes | Yes | `false` | When `true`, emails are validated by SendGrid but not delivered. Useful for staging. |
| `SENDGRID_WEBHOOK_VERIFICATION_KEY` | No | Yes | No | `""` | ECDSA public key for verifying SendGrid Event Webhook signatures. Get from SendGrid Dashboard > Settings > Mail Settings > Event Webhook > Signature Verification. |
| `TEST_EMAIL_OVERRIDE` | No | Yes | Yes | `""` | If set, **all** outbound emails are redirected to this address instead of the actual recipient. Useful for testing with real SendGrid delivery. |

## Email provider (SendGrid or Amazon SES)

`EMAIL_PROVIDER` picks how mail is delivered; everything else (templates, footers, opt-out headers, the `env`/`template` tags, `TEST_EMAIL_OVERRIDE`) is the same for both. The From address and name still come from `SENDGRID_FROM_EMAIL` / `SENDGRID_FROM_NAME`.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `EMAIL_PROVIDER` | No | Yes | Yes | `sendgrid` | `sendgrid` or `ses`. Anything else fails at startup. Switching back is this one setting. |
| `EMAIL_SANDBOX_MODE` | No | Yes | Yes | `false` | Validate but don't deliver, for either provider. `SENDGRID_SANDBOX_MODE=true` also turns it on. With SES, the message is built but SES is not called. |
| `AWS_SES_ACCESS_KEY_ID` | With `ses` | Yes | Yes | `""` | Access key of this environment's send-only IAM user (`cyberx-ses-production` / `cyberx-ses-staging`). Worker secret. |
| `AWS_SES_SECRET_ACCESS_KEY` | With `ses` | Yes | Yes | `""` | Its secret key. Worker secret. Rotate yearly. |
| `AWS_SES_REGION` | No | Yes | Yes | `us-east-2` | The project's SES Region. |
| `AWS_SES_CONFIGURATION_SET` | With `ses` | Yes | Yes | `""` | `cyberx-production` or `cyberx-staging`. Required: the IAM user may only send through its own set, and the set is what publishes bounce/complaint events. Sends are refused without it. |
| `AWS_SES_MAX_SEND_RATE` | No | Yes | Yes | `10` | Messages per second the portal sends to SES (the account allows 14). Throttled calls are also retried with backoff. |

---

## Email Job & Queue

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `BULK_EMAIL_INTERVAL_MINUTES` | No | Yes | Yes | `45` | How often the background email queue processor runs (in minutes). |

---

## Session

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `SESSION_EXPIRY_HOURS` | No | Yes | No | `24` | How long admin/user sessions remain valid before requiring re-login. |

---

## Invitation Reminders

Multi-stage reminder system for participants who haven't confirmed. The background job runs every `REMINDER_CHECK_INTERVAL_HOURS` and processes each enabled stage.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `REMINDER_1_ENABLED` | No | Yes | Yes | `false` | Master toggle for Stage 1 reminders. |
| `REMINDER_1_DAYS_AFTER_INVITE` | No | Yes | Yes | `7` | Days after initial invitation to send Stage 1 reminder. Uses a 3-day eligibility window. |
| `REMINDER_1_MIN_DAYS_BEFORE_EVENT` | No | Yes | Yes | `14` | Minimum days before event start for Stage 1 to fire. Prevents sending if event is imminent. |
| `REMINDER_2_ENABLED` | No | Yes | Yes | `false` | Master toggle for Stage 2 reminders. |
| `REMINDER_2_DAYS_AFTER_INVITE` | No | Yes | Yes | `14` | Days after initial invitation to send Stage 2 reminder. |
| `REMINDER_2_MIN_DAYS_BEFORE_EVENT` | No | Yes | Yes | `7` | Minimum days before event start for Stage 2 to fire. |
| `REMINDER_3_ENABLED` | No | Yes | Yes | `false` | Master toggle for Stage 3 (final) reminders. |
| `REMINDER_3_DAYS_BEFORE_EVENT` | No | Yes | Yes | `3` | Days before event start to send the final "last chance to RSVP" reminder. Fires within a 24-hour window. |
| `REMINDER_CHECK_INTERVAL_HOURS` | No | Yes | Yes | `24` | How often the reminder background job runs. |

**Notes:**
- Each stage can be independently enabled/disabled
- Reminders only go to participants with status `INVITED` or `NO_RESPONSE`
- Event test mode restricts reminders to sponsors only
- Use `POST /api/admin/reminders/trigger` to test without waiting for timeframes

---

## Data Retention

A daily job (`app/tasks/data_retention.py`) applies the retention periods published in the [Privacy Policy](https://cyberxredteam.org/privacy). The defaults match the policy: change a period here only together with the policy.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `RETENTION_ENABLED` | No | Yes | Yes | `false` | Master toggle. When `false` the job runs as a dry run: it records what it would delete (counts only) and changes nothing. |
| `RETENTION_INVITEE_MONTHS` | No | Yes | Yes | `12` | Invitees who never registered are deleted this many months after their latest invitation, unless they asked to be invited to future events. |
| `RETENTION_INACTIVE_ACCOUNT_MONTHS` | No | Yes | Yes | `24` | Accounts are deleted after this many months without taking part in an event. Admin and sponsor roles are exempt. Signing in or an admin retention hold also keeps the account. |
| `RETENTION_INACTIVE_WARNING_DAYS` | No | Yes | Yes | `30` | Days between the deletion notice email and the inactive-account deletion. |
| `RETENTION_LOG_DAYS` | No | Yes | Yes | `365` | Audit log entries, email delivery records, VPN requests, finished email queue rows and synced Keycloak sync rows older than this are deleted. |
| `RETENTION_EVENT_CLOSEOUT_DAYS` | No | Yes | Yes | `30` | Admins get a weekly reminder (and a dashboard warning) for events that ended this many days ago and aren't archived yet. Events are never archived automatically. |
| `RETENTION_JOB_HOUR_UTC` | No | Yes | Yes | `3` | Hour (UTC) the daily job runs, at minute 30. |
| `RETENTION_BATCH_SIZE` | No | Yes | Yes | `5000` | Rows per `DELETE` statement when purging logs, to avoid long locks. |

**Notes:**
- Each run writes one `DATA_RETENTION_RUN` audit entry holding counts only, and each person it deletes gets a `RETENTION_DELETE` entry holding only their user ID and the rule (`never_registered_invitees` or `inactive_accounts`). Both are kept past `RETENTION_LOG_DAYS`. Admin > Settings > Privacy & Data Retention shows the latest run and has a "Dry run now" button (`POST /api/admin/retention/dry-run`).
- Review a dry run against a copy of production data before setting `RETENTION_ENABLED=true`.
- **Orphan VPN config files** (`orphan_vpn_configs` rule): files under `vpn-configs/` in R2 that no VPN credential references and that are more than a day old are deleted. They're left behind when an R2 delete fails during a VPN delete. The rule runs only when `R2_SWEEP_BUCKET` equals `R2_BUCKET` (and R2 isn't stubbed): a bucket shared with another environment would lose that environment's files. It follows `RETENTION_ENABLED` like the other rules, so it only counts until retention is enabled.
- Participant deletion (manual, data-deletion request, or retention) always removes the person's email/name copies from other tables. CPE certificate records keep the printed name so certificates stay verifiable.

---

## Privacy & Consent

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `PRIVACY_POLICY_URL` | No | Yes | Yes | `https://cyberxredteam.org/privacy` | Linked from invitation and reminder emails (`{privacy_policy_url}` template variable; appended automatically to locally rendered templates). |
| `PRIVACY_CONTACT_EMAIL` | No | Yes | Yes | `hello@cyberxredteam.org` | Contact address shown in deletion notices and on the consent-withdrawal page. |
| `ORG_NAME` | No | Yes | Yes | `CyberX Red Team` | Sender name in the footer of optional emails (with `ORG_ADDRESS`). |
| `ORG_ADDRESS` | No | Yes | Yes | `""` | Sender's postal address (CAN-SPAM / CASL), shown only on optional emails, i.e. those carrying an opt-out link (`future_contact_withdraw_url` or `survey_opt_out_url`): as `{{org_address}}` and as a footer line. Essential emails (password reset, credentials, ...) leave it blank. Empty = no address anywhere. On Cloudflare it's a **secret** (`wrangler secret put ORG_ADDRESS --env <env>`), so it stays out of this public repo. |
| `LEGACY_FUTURE_INVITES_ENABLED` | No | Yes | Yes | `true` | Transition toggle. When `true`, people with no recorded future-contact choice (records created before the choice was collected) still receive automatic next-event invitations. Set to `false` once they've had a chance to record a choice. People who chose "no" are never auto-invited, either way. |
| `INVITE_SUPPRESSION_KEY` | No | Yes | Yes | `""` | Key for hashing do-not-invite list entries. Empty = derived from `SECRET_KEY`. Changing it (or `SECRET_KEY` while this is empty) makes existing entries unmatchable. |

**Notes:**
- SendGrid dynamic templates render on SendGrid's side, so add `{{privacy_policy_url}}` (and `{{future_contact_withdraw_url}}` for future-event invitations) to those templates in SendGrid.
- Bulk/custom emails marked "Announcement or future-event invitation" go only to people who asked for them (admins and sponsors always included) and carry a one-click link to stop them.

---

## Personal-Data Export

Access requests: admins export a person's data (Admin > Invitees > Export), people download their own from Profile > Privacy, and a parent/guardian downloads a linked minor's from the portal.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `DATA_EXPORT_LINK_EXPIRY_DAYS` | No | Yes | Yes | `7` | Lifetime of the emailed download link. R2 presigned URLs can't exceed 7 days. |
| `DATA_EXPORT_R2_PREFIX` | No | Yes | Yes | `exports/` | R2 prefix for emailed export ZIPs. |
| `DATA_EXPORT_RETENTION_DAYS` | No | Yes | Yes | `30` | The daily retention job deletes stored export ZIPs older than this. |
| `DATA_EXPORT_SELF_SERVICE_HOURS` | No | Yes | Yes | `24` | One self-service (or guardian) export per person per this many hours. |

**Notes:**
- The emailed link goes only to the address on file. It needs R2 configured and is refused when `STAGING_STUB_EXTERNALS` is set (staging shares production's bucket); "Download" still works there.
- Export contents come from the personal-data registry's per-table allowlists (`app/services/personal_data_registry.py`); secrets and other people's data are never included.
- Admin exports need the `participants.export_data` permission (system Admin role only by default).

---

## VPN (WireGuard)

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `VPN_SERVER_PUBLIC_KEY` | No | Yes | No | `""` | WireGuard server public key. Embedded in generated client configs. |
| `VPN_SERVER_ENDPOINT` | No | Yes | No | `""` | WireGuard server address and port. |
| `VPN_DNS_SERVERS` | No | Yes | No | `10.20.200.1` | DNS servers pushed to VPN clients. |
| `VPN_ALLOWED_IPS` | No | Yes | No | `10.0.0.0/8,fd00:a::/32` | IP ranges routed through the VPN tunnel. |
| `VPN_IMPORT_MAX_FILE_SIZE_MB` | No | Yes | No | `20` | Maximum size in MB for ZIP uploads to `/api/vpn/import`. |
| `VPN_IMPORT_RETENTION_DAYS` | No | Yes | No | `30` | How long to keep completed/failed VPN import job rows before the daily cleanup task removes them. |
| `VPN_IMPORT_R2_PARALLELISM` | No | Yes | No | `10` | Maximum concurrent R2 uploads per import chunk. Lower this if R2 rate-limits or the host is memory-constrained. |

**Notes:**
- Only needed if generating WireGuard VPN credentials for participants
- Safe to leave empty if not using VPN features

---

## PowerDNS-Admin

Used for auto-assigning users to a DNS management account when they log into PowerDNS-Admin via Keycloak SSO.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `POWERDNS_API_URL` | No | Yes | No | `""` | PowerDNS-Admin API base URL. Must end with `/api/v1/pdnsadmin/`. |
| `POWERDNS_USERNAME` | No | Yes | No | `""` | PowerDNS-Admin username for Basic Auth (user/account CRUD). |
| `POWERDNS_PASSWORD` | No | Yes | No | `""` | PowerDNS-Admin password for Basic Auth. |
| `POWERDNS_API_KEY` | No | Yes | No | `""` | API key for PowerDNS server zone operations (created in PowerDNS-Admin UI with Admin/Operator role). Used for zone-account association via `X-API-Key` header. |
| `POWERDNS_ACCOUNT_NAME` | No | Yes | No | `cyberx` | Account name to auto-assign users to on first PowerDNS-Admin login. If the account doesn't exist, it's auto-created and all zones are associated with it. |

**How it works:**
1. User logs into PowerDNS-Admin via Keycloak SSO
2. Keycloak fires a LOGIN webhook with `client_id=powerdns-admin`
3. The webhook handler queries PowerDNS-Admin to check if the user has accounts
4. If not, the user is added to the configured account (created if needed)
5. On first account creation, all existing zones are associated with the account

---

## Keycloak SSO Integration

Used for syncing participant credentials to Keycloak for SSO access to exercise infrastructure (PowerDNS-Admin, Guacamole, etc.).

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `KEYCLOAK_URL` | No | Yes | Yes | `""` | Keycloak base URL (no trailing slash). |
| `KEYCLOAK_REALM` | No | Yes | Yes | `cyberx` | Keycloak realm name. |
| `KEYCLOAK_ADMIN_CLIENT_ID` | No | Yes | Yes | `admin-cli` | Service account client ID with `manage-users` realm role. |
| `KEYCLOAK_ADMIN_CLIENT_SECRET` | No | Yes | Yes | `""` | Client secret for the service account. |
| `KEYCLOAK_USER_GROUPS` | No | Yes | Yes | `""` | Comma-separated Keycloak group names to assign synced users to (e.g., `cyberx-users,participants`). |
| `KEYCLOAK_WEBHOOK_SECRET` | No | Yes | No | `""` | HMAC-SHA256 secret for verifying inbound Keycloak event webhooks (from p2-inc/keycloak-events plugin). |
| `KEYCLOAK_WEBHOOK_DEBUG` | No | Yes | No | `false` | Log raw webhook payloads for debugging signature/payload issues. |

**Setup steps:**
1. Create a confidential client in Keycloak (e.g., `admin-cli`) with service account enabled
2. Assign the client the `manage-users` realm role
3. Set `KEYCLOAK_URL`, `KEYCLOAK_ADMIN_CLIENT_SECRET`
4. Set `PASSWORD_SYNC_ENABLED=true` when ready to start syncing

---

## Password Sync (Keycloak)

Controls the background job that syncs participant credentials to Keycloak.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `PASSWORD_SYNC_ENABLED` | No | Yes | Yes | `false` | Master toggle. Keep `false` until Keycloak is fully stood up and reachable. |
| `PASSWORD_SYNC_INTERVAL_MINUTES` | No | Yes | Yes | `5` | How often the background sync job runs. |
| `PASSWORD_SYNC_MAX_RETRIES` | No | Yes | Yes | `5` | Max API-error retries per user before giving up. Connectivity errors (Keycloak unreachable) do **not** consume retries. |

**Notes:**
- Only syncs users with role `invitee` or `sponsor` (admins are excluded)
- Sync is queued on: participant confirmation, password change, password reset, admin manual trigger, user deactivation/reactivation (admin edit or bulk action), and a minor's access being suspended/resumed
- Deactivated users (and minors not cleared for the event) are **disabled** in Keycloak, not deleted; reactivation re-enables them. These enable/disable rows are queued only when `PASSWORD_SYNC_ENABLED` is `true` and `KEYCLOAK_URL` is set, and pending ones expire after 14 days (daily data-retention job)
- The job gracefully handles Keycloak being unreachable -- it will succeed on the next interval once Keycloak is up

---

## Discord Integration

Unique, single-use Discord invite links for confirmed participants. Cipherbot (the Discord bot) creates
them: the portal marks a participation as needing an invite, the bot polls
`GET /api/bot/invites/pending-creation` and reports each invite to `POST /api/bot/invites/created`
(see `docs/bot-api-spec.md`). The portal holds no Discord token.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `DISCORD_INVITE_ENABLED` | No | Yes | No | `false` | Master toggle. Also requires `discord_channel_id` to be set on the event. |
| `BOT_API_KEY` | No | Yes | No | `""` | Legacy shared bot key; prefer a service API key with the `bot.manage_invites` scope. |

**Setup steps:**
1. Give Cipherbot a service API key with the `bot.manage_invites` scope
2. Set the `discord_channel_id` on the event via the admin API
3. Set `DISCORD_INVITE_ENABLED=true`

---

## OpenStack Integration

Used for provisioning virtual machine instances on OpenStack infrastructure.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `OS_AUTH_URL` | No | Yes | No | `""` | Keystone authentication endpoint. |
| `OS_AUTH_TYPE` | No | Yes | No | `v3applicationcredential` | Auth method: `v3applicationcredential` or `password`. |
| `OS_APPLICATION_CREDENTIAL_ID` | No | Yes | No | `""` | Application credential ID (for `v3applicationcredential` auth). |
| `OS_APPLICATION_CREDENTIAL_SECRET` | No | Yes | No | `""` | Application credential secret. |
| `OS_USERNAME` | No | Yes | No | `""` | OpenStack username (for `password` auth). |
| `OS_PASSWORD` | No | Yes | No | `""` | OpenStack password (for `password` auth). |
| `OS_PROJECT_NAME` | No | Yes | No | `""` | OpenStack project/tenant name (for `password` auth). |
| `OS_USER_DOMAIN_NAME` | No | Yes | No | `Default` | User domain name. |
| `OS_PROJECT_DOMAIN_NAME` | No | Yes | No | `Default` | Project domain name. |
| `OS_NOVA_URL` | No | Yes | No | `""` | Nova (compute) API URL. Auto-discovered from Keystone catalog if empty. |
| `OS_NEUTRON_URL` | No | Yes | No | `""` | Neutron (networking) API URL. Auto-discovered if empty. |
| `OS_GLANCE_URL` | No | Yes | No | `""` | Glance (image) API URL. Auto-discovered if empty. |

### Default Instance Configuration

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `OS_DEFAULT_FLAVOR_ID` | No | Yes | No | `""` | Default compute flavor. Can be overridden per-request. |
| `OS_DEFAULT_IMAGE_ID` | No | Yes | No | `""` | Default OS image. Can be overridden per-request. |
| `OS_DEFAULT_NETWORK_ID` | No | Yes | No | `""` | Default network. Can be overridden per-request. |
| `OS_DEFAULT_KEY_NAME` | No | Yes | No | `""` | Default SSH keypair name. Can be overridden per-request. |

---

## DigitalOcean Integration

Used for provisioning droplets on DigitalOcean as an alternative to OpenStack.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `DO_API_TOKEN` | No | Yes | No | `""` | DigitalOcean API token. |
| `DO_DEFAULT_REGION` | No | Yes | No | `nyc1` | Default droplet region. |
| `DO_DEFAULT_SIZE` | No | Yes | No | `s-1vcpu-1gb` | Default droplet size slug. |
| `DO_DEFAULT_IMAGE` | No | Yes | No | `ubuntu-22-04-x64` | Default droplet image. |
| `DO_SSH_KEY_ID` | No | Yes | No | `""` | SSH key ID or fingerprint to inject into droplets. |

---

## Download Links (Cloudflare R2 / nginx)

Used for generating time-limited, secure download links for participant resources (e.g., VPN configs, tools).

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `DOWNLOAD_LINK_MODE` | No | Yes | No | `r2` | Download link backend: `r2` (Cloudflare R2 presigned URLs) or `nginx` (nginx `secure_link` module). |
| `DOWNLOAD_LINK_EXPIRY` | No | Yes | No | `3600` | Link expiry time in seconds (default 1 hour). |

### Cloudflare R2 Mode (`DOWNLOAD_LINK_MODE=r2`)

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `R2_ACCOUNT_ID` | No | Yes | No | `""` | Cloudflare account ID. |
| `R2_ACCESS_KEY_ID` | No | Yes | No | `""` | R2 S3-compatible access key. |
| `R2_SECRET_ACCESS_KEY` | No | Yes | No | `""` | R2 S3-compatible secret key. |
| `R2_BUCKET` | No | Yes | No | `""` | R2 bucket name. |
| `R2_CUSTOM_DOMAIN` | No | Yes | No | `""` | Custom domain for R2 bucket (optional, uses R2 default URL if empty). |
| `R2_SWEEP_BUCKET` | No | Yes | Yes | `""` | Set to the same value as `R2_BUCKET` to confirm that bucket belongs to this environment only. Turns on the daily orphan VPN config sweep (see Data Retention). Leave empty if any other environment uses the bucket. |

### nginx Mode (`DOWNLOAD_LINK_MODE=nginx`)

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `DOWNLOAD_SECRET` | No | Yes | No | `""` | Shared secret for nginx `secure_link` MD5 hash generation. |
| `DOWNLOAD_BASE_URL` | No | Yes | No | `""` | Base URL for nginx-served download files. |

---

## Render API (legacy)

> Render was retired on 2026-12-05. These settings drove the old Render sidecar provider and are unset everywhere; on Cloudflare (`SIDECAR_PROVIDER=cloudflare`) Gotenberg and step-ca run as portal containers.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `RENDER_API_KEY` | No | Yes | No | `""` | Render.com API key for sidecar lifecycle management (Gotenberg, step-ca). |
| `RENDER_OWNER_ID` | No | Yes | No | `""` | Render owner/team ID. Required for dynamically creating new private services (step-ca sidecars). Find via `curl -s -H "Authorization: Bearer $RENDER_API_KEY" https://api.render.com/v1/owners \| jq '.[0].owner.id'`. |
| `RENDER_REPO_URL` | No | Yes | No | `""` | GitHub repo URL for creating new Render services (e.g., `https://github.com/org/repo`). Required for step-ca sidecar creation. |
| `GOTENBERG_RENDER_SERVICE_ID` | No | Yes | No | `""` | Render service ID for the Gotenberg sidecar (CPE PDF generation). |

---

## step-ca (TLS Certificate Issuance)

Used for self-service TLS certificate issuance via step-ca sidecars. Each CA chain gets its own step-ca instance running as a Render private service.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `STEPCA_PROVISIONER_PASSWORD` | Yes (for TLS) | Yes | No | `""` | Password for the step-ca JWK provisioner. Shared across all step-ca instances. Generate with `openssl rand -hex 32`. |
| `STEPCA_DEFAULT_DURATION` | No | Yes | No | `2160h` | Default certificate validity duration (2160h = 90 days). Can be overridden per CA chain. |
| `STEPCA_CA_FILES_R2_PREFIX` | No | Yes | No | `tls/ca-chains` | R2 object key prefix for storing encrypted CA files. |

**Prerequisites:**
- `RENDER_API_KEY` and `RENDER_OWNER_ID` must be set (for creating step-ca sidecar services on Render)
- `R2_*` variables must be configured (CA files and certificates are stored in R2)
- `ENCRYPTION_KEY` should be set (private keys are encrypted with Fernet before R2 storage)

**How it works:**
1. Admin uploads root + intermediate CA PEM files via the UI
2. Files are validated (PEM format, chain integrity), private keys encrypted, and stored in R2
3. Admin clicks "Initialize" → creates a new Render private service running step-ca with CA files as base64 env vars
4. step-ca entrypoint: initializes with throwaway CA → replaces with uploaded CAs → starts signing server
5. Admin manually starts/stops sidecar via UI (resume/suspend on Render)
6. Participants request certificates: domain validated against PowerDNS → CSR generated → signed via step-ca `/1.0/sign` → cert+key stored in R2
7. Participants download zip bundle containing `{domain}.crt` (leaf + intermediate PEM), `{domain}.key` (private key PEM), `ca-chain.crt` (intermediate + root PEM)

---

## CPE Certificate Generation

Used for generating Continuing Professional Education certificates as PDFs.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `CPE_TEMPLATE_R2_KEY` | No | Yes | No | `""` | R2 object key for the DOCX certificate template (e.g., `templates/cpe_template.docx`). Required if issuing CPE certificates. |
| `CPE_SIGNATURE_1_R2_KEY` | No | Yes | No | `""` | R2 object key for the first signer's signature image (PNG with transparent background). |
| `CPE_SIGNATURE_2_R2_KEY` | No | Yes | No | `""` | R2 object key for the second signer's signature image (PNG with transparent background). |
| `CPE_SIGNER_1_NAME` | No | Yes | No | `""` | First signer name and title printed on certificates (e.g., `Wes Spencer / Director`). |
| `CPE_SIGNER_2_NAME` | No | Yes | No | `""` | Second signer name and title printed on certificates (e.g., `Yves Manzi / Lead Instructor`). |
| `CPE_CONVERSION_MODE` | No | Yes | No | `gotenberg` | PDF conversion backend: `gotenberg` (Gotenberg/LibreOffice) or `libreoffice` (local LibreOffice). |
| `GOTENBERG_URL` | No | Yes | No | `""` | Gotenberg service URL (e.g., `http://gotenberg:3000`). Required if `CPE_CONVERSION_MODE=gotenberg`. For Render.com, the Gotenberg sidecar URL is auto-discovered. |
| `CPE_HOURS_DEFAULT` | No | Yes | No | `32.0` | Default CPE credit hours per certificate. |

**Prerequisites:**
- `R2_*` variables must be configured (template, signature, and generated PDFs are stored in R2)
- Gotenberg must be running (either Docker sidecar or Render private service)
- `GOTENBERG_RENDER_SERVICE_ID` must be set if using Render (for auto-resume/suspend)

**How it works:**
1. DOCX template is downloaded from R2 (cached in memory after first fetch)
2. Template is filled with participant data using python-docx
3. Filled DOCX is converted to PDF via Gotenberg (LibreOffice)
4. Signature image is overlaid on the PDF using reportlab + pypdf
5. Final PDF is uploaded to R2
6. Participants download via time-limited signed R2 URLs

---

## Instance Agent

Controls the instance agent system for executing remote tasks on provisioned instances.

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `AGENT_TASK_TIMEOUT_MINUTES` | No | Yes | No | `10` | Maximum time an agent task can run before being marked as timed out. |
| `AGENT_HEARTBEAT_STALE_MINUTES` | No | Yes | No | `2` | Minutes before an agent heartbeat is considered stale (agent offline). |
| `AGENT_TRUST_PROXY_HEADERS` | No | Yes | No | `false` | Trust `X-Forwarded-For` header for agent IP detection. Set `true` behind a reverse proxy (e.g. the Cloudflare edge Worker). |

---

## Background Scheduler Control

| Variable | Required | Web | Worker | Default | Description |
|----------|----------|-----|--------|---------|-------------|
| `ENABLE_SCHEDULER_IN_WEB` | No | Yes | No | `false` | Run the background scheduler inside the web process. **Only for local development** -- use a dedicated worker service in production. |

**Warning:** Running with `--workers 2+` and `ENABLE_SCHEDULER_IN_WEB=true` causes duplicate job execution.

---

## Docker Compose Only

These variables are only used in the Docker Compose production stack (`docker-compose.prod.yml`). They are **not** read by the Python application directly.

### PostgreSQL

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `POSTGRES_DB` | No | `cyberx_events` | PostgreSQL database name. |
| `POSTGRES_USER` | No | `cyberx` | PostgreSQL username. |
| `POSTGRES_PASSWORD` | Yes | - | PostgreSQL password. The app's `DATABASE_URL` is constructed from these values in docker-compose. |

### Redis

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `REDIS_PASSWORD` | Yes | - | Redis password. Used by the `redis-server --requirepass` command. |

### step-ca Sidecar (Docker)

These are passed directly to the step-ca container and are set automatically during CA chain initialization.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `STEPCA_ROOT_CERT_B64` | No | `""` | Base64-encoded root CA certificate PEM. |
| `STEPCA_SIGNING_CERT_B64` | No | `""` | Base64-encoded signing (intermediate) certificate PEM. |
| `STEPCA_SIGNING_KEY_B64` | No | `""` | Base64-encoded signing private key PEM. |
| `STEPCA_PROVISIONER_NAME` | No | `cyberx` | step-ca JWK provisioner name. |

### Database Backups

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `BACKUP_SCHEDULE` | No | `0 2 * * *` | Cron schedule for database backups (default: daily at 2 AM UTC). |
| `BACKUP_RETENTION_DAYS` | No | `30` | Number of days to retain backup files before automatic deletion. |

### Monitoring (Optional Profile)

These are only used when running with the `monitoring` Docker Compose profile (`docker compose --profile monitoring up`).

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `GRAFANA_PASSWORD` | Yes (if monitoring) | - | Grafana admin password. |

---

## Staging vs Production

| Variable | Staging | Production |
|----------|---------|------------|
| `ENVIRONMENT` | `staging` | `production` |
| `DEBUG` | `true` or `false` | `false` |
| `SENDGRID_SANDBOX_MODE` | `true` (no real emails) | `false` |
| `FRONTEND_URL` | `https://staging.events.cyberxredteam.org` | `https://events.cyberxredteam.org` |
| `ALLOWED_HOSTS` | `staging.events.cyberxredteam.org` | `events.cyberxredteam.org` |
| `TEST_EMAIL_OVERRIDE` | your test email address | `""` (empty) |

---

## Quick Reference

### Minimal (Local Development)

```bash
DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/cyberx_events
SECRET_KEY=dev-secret-key-change-in-production
SENDGRID_API_KEY=SG.your-key
SENDGRID_FROM_EMAIL=noreply@example.com
DEBUG=true
ENABLE_SCHEDULER_IN_WEB=true
```

### Minimal (Production)

```bash
DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/cyberx_events
SECRET_KEY=<64-char-random-string>
SENDGRID_API_KEY=SG.your-key
SENDGRID_FROM_EMAIL=noreply@cyberxredteam.org
ENVIRONMENT=production
ADMIN_EMAIL=admin@cyberxredteam.org
ADMIN_PASSWORD=<secure-password>
FRONTEND_URL=https://events.cyberxredteam.org
ALLOWED_HOSTS=events.cyberxredteam.org
```

### TLS Certificate Issuance (step-ca)

```bash
# Required: Render API for creating step-ca sidecar services
RENDER_API_KEY=rnd_abcdef1234567890abcdef1234567890
RENDER_OWNER_ID=usr-abcdef1234567890   # or tea-abcdef1234567890 for teams

# Required: step-ca provisioner password (shared across all instances)
STEPCA_PROVISIONER_PASSWORD=a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2

# Required: R2 storage for CA files and certificates
R2_ACCOUNT_ID=abcdef1234567890abcdef1234567890
R2_ACCESS_KEY_ID=abcdef1234567890abcdef1234567890
R2_SECRET_ACCESS_KEY=abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890
R2_BUCKET=cyberx-assets

# Required: Encryption key for private key storage
ENCRYPTION_KEY=abcdefghijklmnopqrstuvwxyz1234567890ABCDEFG=

# Optional: Override default certificate duration (default: 2160h = 90 days)
STEPCA_DEFAULT_DURATION=2160h

# Optional: Override R2 prefix for CA files (default: tls/ca-chains)
STEPCA_CA_FILES_R2_PREFIX=tls/ca-chains

# Required for domain validation: PowerDNS must be configured
POWERDNS_API_URL=https://dns-admin.example.com/api/v1/pdnsadmin/
POWERDNS_API_KEY=your-powerdns-api-key
```

---

## Security Notes

**Secrets vs settings on Cloudflare:**
- Secrets (keys, passwords, tokens, `DATABASE_URL`, `ORG_ADDRESS`) are Worker secrets: `wrangler secret put <NAME> --env <staging|production>`. They're never committed; this repo is public.
- Non-secret settings live in the Worker's `wrangler.jsonc` `vars`, per environment.
- `cloudflare/workers/portal/src/env.ts` lists which names are passed into the portal container.

**Password encoding in DATABASE_URL:**
- `@` -> `%40`, `#` -> `%23`, `$` -> `%24`, `:` -> `%3A`

---

## Troubleshooting

**"Pydantic validation error" on startup:**
- `DATABASE_URL` is the only strictly required variable. All others have defaults.
- `SECRET_KEY` is required for the web service but not for standalone scripts.

**"Emails not sending":**
- Check `SENDGRID_SANDBOX_MODE` (true = validated but not delivered)
- Check `TEST_EMAIL_OVERRIDE` (redirects all emails to one address)
- Verify `SENDGRID_FROM_EMAIL` is verified in SendGrid dashboard

**"Keycloak sync disabled" in admin UI:**
- `PASSWORD_SYNC_ENABLED` must be `true` (check spelling)
- Settings are cached at startup -- restart after changing env vars

**"Scheduler running twice / duplicate emails":**
- Set `ENABLE_SCHEDULER_IN_WEB=false` in production
- Use dedicated worker service for background jobs

**"Admin user not created on startup":**
- Only creates if **zero** admin users exist in the database
- Check both `ADMIN_EMAIL` and `ADMIN_PASSWORD` are set

---

## Related Documentation

- [Setup Guide](SETUP.md)
- [Admin Guide](ADMIN_GUIDE.md)
- [Testing Email Guide](TESTING_EMAIL_GUIDE.md)
- [Keycloak Password Sync Design](backend/docs/keycloak-password-sync-design.md)


## Cloudflare / PlanetScale migration settings (pre-cutover)

All default to the current behaviour. Details: [docs/CLOUDFLARE_MIGRATION.md](docs/CLOUDFLARE_MIGRATION.md#secrets-and-variables).

| Variable | Default | Description |
|---|---|---|
| `SCHEDULER_MODE` | `apscheduler` | `external`: periodic jobs are triggered by the Cloudflare cron Worker via `/api/internal/jobs/{name}` |
| `INTERNAL_API_SECRET` | empty | Shared secret (`X-Internal-Auth`) for `/api/internal/*`; empty = those routes return 404 |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | `20`, `50` | SQLAlchemy pool (PlanetScale: `5`, `5`) |
| `DB_POOL_RECYCLE_SECONDS`, `DB_POOL_TIMEOUT_SECONDS` | `-1`, `30` | Pool recycle (PlanetScale: `1800`) and checkout timeout |
| `DB_SSL_MODE` | empty | `require`, `verify-ca` or `verify-full`; `sslmode` in `DATABASE_URL` is also honoured |
| `DB_SSL_ROOT_CERT` | empty | CA bundle for `verify-*` (empty = system trust store) |
| `DB_PGBOUNCER_MODE` | `false` | Set when connecting through a transaction-mode PgBouncer |
| `DB_APPLICATION_NAME` | empty | `application_name` for `pg_stat_activity` / Insights |
| `SIDECAR_PROVIDER` | `render` | `cloudflare` selects the (not yet implemented) Cloudflare Containers sidecar manager |
| `CLOUDFLARE_SIDECAR_URL` | empty | Sidecar control Worker URL (Phase 3) |
| `DOWNLOAD_LINK_MODE` | `r2` | New value `edge`: links served by the edge Worker from R2 (`DOWNLOAD_SECRET`, `DOWNLOAD_BASE_URL`) |
| `RUN_MIGRATIONS_ON_START` | `true` | Container image only: run `alembic upgrade head` before starting uvicorn |
