# CyberX Event Management System

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/downloads/)
[![Tests](https://github.com/CyberX-Red-Team/cyberx-event-mgmt/actions/workflows/test.yml/badge.svg?branch=staging)](https://github.com/CyberX-Red-Team/cyberx-event-mgmt/actions/workflows/test.yml)

The portal that runs CyberX Red Team events. It handles invitations and sponsors, VPN credentials, cloud instances and redirectors, TLS and CPE certificates, email, and the Discord and Keycloak integrations. It is live at <https://events.cyberxredteam.org>.

---

## 📋 Features

- **Participants and sponsors:**
  - invitations, confirmations and reminders;
  - sponsors manage their own invitees;
  - system roles (admin, sponsor, invitee) plus custom roles with per-permission overrides;
  - participation history across years;
  - a do-not-invite list.
- **Event lifecycle:**
  - test mode;
  - terms acceptance;
  - participant actions, such as in-person confirmation;
  - archive as a background job, with preview and audit.
- **Under-18 participants:** guardian linking and consent gate access to event resources.
- **Privacy:**
  - retention jobs;
  - personal-data export and deletion;
  - one registry of where each person's data lives.
- **VPN:**
  - WireGuard credential pools per event;
  - import and delete as background jobs;
  - participant self-request;
  - automatic assignment to instances.
- **Cloud instances:**
  - templates for DigitalOcean and OpenStack;
  - per-provider and per-template caps;
  - cloud-init;
  - an on-instance agent ([`agent/`](agent/)) with a task queue;
  - license slots.
- **Redirectors:**
  - SSH-managed nginx redirectors with stream configs;
  - provisioning from templates;
  - DNS through PowerDNS;
  - reboot through the cloud provider.
- **TLS:** a CA chain per event on Smallstep step-ca; participants request and download certificates.
- **CPE certificates:** PDF certificates generated with Gotenberg; bulk issue and regenerate run as background jobs.
- **Email:**
  - Amazon SES delivery;
  - Jinja templates synced to the database;
  - workflows;
  - a queue with retries;
  - bounce and complaint suppression from SES events.
- **Integrations:**
  - **Keycloak** user and password sync;
  - **Discord**: bots call `/api/bot/*` with scoped service API keys to create and revoke invites and to reconcile server roles from platform-managed Discord role labels. See [docs/bot-api-spec.md](docs/bot-api-spec.md).
- **Admin:** dashboard, audit log, email queue, service API keys, settings.

---

## 🏗️ Architecture

```
browser ──► edge Worker ──► portal Worker ──► FastAPI container ──► PlanetScale Postgres
            (routes, R2                        │
             downloads)                        ├─► Gotenberg sidecar (CPE PDFs, on demand)
                                               └─► step-ca sidecars (one per CA chain)

cron Worker ──────────────────────► portal internal job endpoints

SES (via SNS) / Keycloak ──► webhooks Worker ──► Queue ──► queue consumer ──► Postgres (Hyperdrive)

files (VPN configs, certificates, PDFs) ──► Cloudflare R2
```

- **Hosting:** Cloudflare Workers and Containers. The edge Worker owns the public hostname. The portal Worker runs the FastAPI container and starts the sidecars on demand.
- **Scheduled jobs:** in deployed environments, the cron Worker calls the portal's internal job endpoints (`SCHEDULER_MODE=external`). Local development uses the built-in APScheduler instead. The jobs are listed in [`backend/app/tasks/registry.py`](backend/app/tasks/registry.py).
- **Webhooks:** delivery and Keycloak events go onto a Cloudflare Queue first, so a slow or restarting portal doesn't lose them.
- **Database:** PlanetScale Postgres, reached through Hyperdrive from the Workers.
- **Portability:** the container image ([`backend/Dockerfile`](backend/Dockerfile)) also runs on any Docker host.

More detail: [docs/CLOUDFLARE_MIGRATION.md](docs/CLOUDFLARE_MIGRATION.md).

---

## 🧰 Tech Stack

| Area | Technology |
|---|---|
| Backend | Python 3.12, FastAPI, SQLAlchemy 2 (async, asyncpg), Alembic |
| Database | PostgreSQL (PlanetScale in production) |
| Frontend | Server-rendered Jinja2 templates and vanilla JavaScript, served by FastAPI |
| Email | Amazon SES |
| Hosting | Cloudflare Workers, Containers, R2, Hyperdrive and Queues |
| Sidecars | Gotenberg (PDF), Smallstep step-ca (TLS) |
| CI/CD | GitHub Actions: pytest, Vitest, lint, and Cloudflare deploys |

---

## 🚀 Local Development

Prerequisites: Python 3.12, Docker, and Node.js 22 (only for the Workers).

```bash
git clone https://github.com/CyberX-Red-Team/cyberx-event-mgmt.git
cd cyberx-event-mgmt

# Postgres (and Redis) for local development
docker compose up -d postgres redis

cd backend
python3.12 -m venv venv
source venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

cp .env.example .env
# then edit .env:
#   DATABASE_URL=postgresql+asyncpg://cyberx:changeme@localhost:5432/cyberx_events  (docker-compose.yml)
#   SECRET_KEY and ENCRYPTION_KEY: see ENVIRONMENT_VARIABLES.md
alembic upgrade head

# First admin: set ADMIN_EMAIL and ADMIN_PASSWORD in .env (created at startup
# when no admin exists), or run:
python scripts/create_admin.py admin@example.org 'choose-a-password'

uvicorn app.main:app --reload
```

- `docker compose` keeps the database in the `cyberx-event-mgmt_postgres_data` volume, so an existing local database is reused, and `alembic upgrade head` migrates it. For a fresh start, run `docker compose down -v` first. This deletes that local data.
- App: <http://localhost:8000>. Health check: <http://localhost:8000/health>.
- API docs at `/api/docs` appear only when `DEBUG=true`.
- Outside services (email, cloud providers, Keycloak, Discord, R2) are configured in `.env`. The portal starts without them; the features that use them don't work until they're set.

More: [SETUP.md](SETUP.md), [INSTALL.md](INSTALL.md), [DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md) and [ENVIRONMENT_VARIABLES.md](ENVIRONMENT_VARIABLES.md).

---

## 🧪 Testing

```bash
# Backend: SQLite in memory by default
cd backend && pytest

# Same suite against PostgreSQL
TEST_DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/cyberx_test pytest

# Cloudflare Workers
cd cloudflare && npm ci && npx vitest run
```

CI runs the backend suite, a PostgreSQL integration run and the Workers tests on every pull request.

---

## 📦 Deployment

- **Staging:** merging to the `staging` branch deploys to staging ([`deploy-cloudflare-staging.yml`](.github/workflows/deploy-cloudflare-staging.yml)).
- **Production:**
  1. open a `staging` → `main` pull request;
  2. push an annotated `v*` tag;
  3. a reviewer approves the deploy ([`deploy-cloudflare-production.yml`](.github/workflows/deploy-cloudflare-production.yml)).
- **Migrations:** `alembic upgrade head` runs as a step of the deploy workflow.
- **Other workflows:** database backup to R2, staging reset and staging seed.

---

## 📚 Documentation

| Topic | Document |
|---|---|
| Running events (admins) | [ADMIN_GUIDE.md](ADMIN_GUIDE.md), [EVENT_MANAGEMENT.md](EVENT_MANAGEMENT.md) |
| Setup and configuration | [SETUP.md](SETUP.md), [INSTALL.md](INSTALL.md), [ENVIRONMENT_VARIABLES.md](ENVIRONMENT_VARIABLES.md) |
| Development | [DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md), [CONTRIBUTING.md](CONTRIBUTING.md) |
| Hosting and deployment | [docs/CLOUDFLARE_MIGRATION.md](docs/CLOUDFLARE_MIGRATION.md), [DEPLOYMENT_SUMMARY.md](DEPLOYMENT_SUMMARY.md) |
| Roles, permissions and Discord labels | [docs/ROLES_AND_PERMISSIONS.md](docs/ROLES_AND_PERMISSIONS.md) |
| Discord bot API | [docs/bot-api-spec.md](docs/bot-api-spec.md) |
| Redirectors | [docs/REDIRECTOR_MANAGEMENT.md](docs/REDIRECTOR_MANAGEMENT.md) |
| VPN and instance provisioning | [docs/VPN_INSTANCE_PROVISIONING.md](docs/VPN_INSTANCE_PROVISIONING.md), [CLOUD_INIT_TEMPLATE_VARIABLES.md](CLOUD_INIT_TEMPLATE_VARIABLES.md) |
| Email templates, event lifecycle, Keycloak sync | [backend/docs/](backend/docs/) |
| Security policy | [SECURITY.md](SECURITY.md) |

---

## 🔐 Security

Sessions are stored in the database. State-changing requests require a CSRF token. Access uses role-based permissions with custom roles. Sensitive fields are encrypted at rest, security-relevant actions are audit-logged, and login and VPN requests are rate-limited.

**Please report vulnerabilities privately through GitHub Security Advisories, as described in [SECURITY.md](SECURITY.md).** Don't open a public issue.

---

## 🤝 Contributing

Branch from `staging` and open pull requests against `staging`. See [CONTRIBUTING.md](CONTRIBUTING.md).

## 🗺️ Issues and Roadmap

Bugs, planned work and feature requests are tracked in [GitHub Issues](https://github.com/CyberX-Red-Team/cyberx-event-mgmt/issues). The current version is in [`backend/app/version.py`](backend/app/version.py) and the [releases](https://github.com/CyberX-Red-Team/cyberx-event-mgmt/releases).

---

## 📄 License

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.

Copyright © 2026 CyberX Red Team

## 🙏 Acknowledgments

Built with FastAPI, SQLAlchemy, Alembic and PostgreSQL. Hosted on Cloudflare (Workers, Containers, R2, Hyperdrive, Queues) and PlanetScale. Email is sent with Amazon SES. PDFs come from Gotenberg and certificates from Smallstep step-ca.

Development assisted by Claude Code (Anthropic).
