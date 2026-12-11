# syntax=docker/dockerfile:1.7
#
# CyberX portal (FastAPI) image for Cloudflare Containers (and any Docker host).
#
# Build context is the REPOSITORY ROOT (the app loads ../frontend/templates):
#   docker build -f backend/Dockerfile -t cyberx-portal --build-arg GIT_COMMIT=$(git rev-parse HEAD) .
# backend/Dockerfile.dockerignore is an allowlist: only app code, migrations
# and frontend assets enter the image (never .env files, dumps or plans/).
#
# Runtime knobs (env):
#   RUN_MIGRATIONS_ON_START  true (default, same as Render's startCommand) |
#                            false (migrations run as a separate deploy step)
#   PORT                     default 8000
#   FORWARDED_ALLOW_IPS      default "*": trust X-Forwarded-For from the edge
#                            Worker. Safe only because the container is not
#                            reachable except through the Worker.

ARG PYTHON_VERSION=3.12.8

FROM python:${PYTHON_VERSION}-slim-bookworm AS deps
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY backend/requirements.txt /tmp/requirements.txt
# All dependencies ship manylinux wheels for CPython 3.12, so no compiler is needed.
RUN pip install --only-binary=:all: -r /tmp/requirements.txt

FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime
ARG GIT_COMMIT=""
# libcairo2: cairosvg (CPE certificate rendering) loads it at runtime.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libcairo2 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin app
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GIT_COMMIT=${GIT_COMMIT} \
    RUN_MIGRATIONS_ON_START=true \
    PORT=8000
COPY --from=deps /opt/venv /opt/venv
WORKDIR /app/backend
COPY --chown=app:app frontend /app/frontend
# Served by /api/agent/install/* for instance cloud-init (routes/agent.py: _AGENT_DIR).
COPY --chown=app:app agent /app/agent
COPY --chown=app:app backend/alembic.ini backend/docker-entrypoint.sh ./
COPY --chown=app:app backend/migrations ./migrations
COPY --chown=app:app backend/app ./app
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/health', timeout=4)"
ENTRYPOINT ["/bin/sh", "/app/backend/docker-entrypoint.sh"]
