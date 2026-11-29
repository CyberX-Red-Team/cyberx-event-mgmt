#!/bin/sh
# Container entrypoint for the portal image (backend/Dockerfile).
set -eu

if [ "${RUN_MIGRATIONS_ON_START:-true}" = "true" ]; then
  # Same as Render's startCommand. Set RUN_MIGRATIONS_ON_START=false when the
  # deploy pipeline runs `alembic upgrade head` with the migration role instead
  # (deploy-cloudflare-*.yml): the app role then needs no DDL rights.
  echo "Running database migrations (RUN_MIGRATIONS_ON_START=true)"
  alembic upgrade head
fi

# One worker: the app keeps in-process state (APScheduler one-shot jobs,
# rate-limit caches). --proxy-headers so request.client is the real user IP
# forwarded by the edge Worker.
exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" \
  --workers 1 \
  --proxy-headers \
  --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-*}"
