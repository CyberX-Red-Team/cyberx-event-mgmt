"""Engine options shared by the app, the instance-sync scheduler and Alembic.

Defaults reproduce the engine this app always used (pool 20 + 50 overflow,
pre-ping, JIT off, SQLAlchemy's prepared-statement cache off). The DB_*
settings make it suitable for PlanetScale Postgres:

* TLS: ``DB_SSL_MODE=verify-full`` verifies the server certificate and
  hostname (``DB_SSL_ROOT_CERT`` or the system trust store).
* ``sslmode``/``sslrootcert`` in DATABASE_URL (as PlanetScale and most
  providers hand out) are translated into asyncpg's ``ssl`` argument.
  Previously SQLAlchemy passed ``sslmode`` straight to ``asyncpg.connect()``,
  which rejects it, so such a URL crashed the app at first connect.
* ``DB_PGBOUNCER_MODE``: for a transaction-mode pooler. asyncpg's own
  statement cache is disabled and prepared statements get unique names, so
  a statement prepared on one server connection is never reused on another.
"""
from __future__ import annotations

import ssl as ssl_lib
import uuid
from typing import Any

from sqlalchemy.engine import make_url

_SSL_QUERY_KEYS = ("sslmode", "sslrootcert")


def _ssl_arg(mode: str, root_cert: str) -> Any:
    mode = mode.lower()
    if mode in ("disable",):
        return False
    if mode in ("allow", "prefer", "require"):
        # Encrypted, certificate not verified (libpq semantics for "require").
        return mode
    if mode in ("verify-ca", "verify-full"):
        ctx = ssl_lib.create_default_context(cafile=root_cert or None)
        ctx.check_hostname = mode == "verify-full"
        ctx.verify_mode = ssl_lib.CERT_REQUIRED
        return ctx
    raise ValueError(f"Unsupported DB_SSL_MODE: {mode!r}")


def build_engine_options(settings, *, for_migrations: bool = False) -> tuple[str, dict[str, Any]]:
    """Return ``(url, create_async_engine kwargs)`` for the configured database."""
    url = make_url(settings.async_database_url)
    url_ssl_mode = url.query.get("sslmode")
    url_root_cert = url.query.get("sslrootcert")
    if any(k in url.query for k in _SSL_QUERY_KEYS):
        url = url.difference_update_query(_SSL_QUERY_KEYS)
    if isinstance(url_ssl_mode, tuple):
        url_ssl_mode = url_ssl_mode[-1]
    if isinstance(url_root_cert, tuple):
        url_root_cert = url_root_cert[-1]

    is_postgres = url.get_backend_name() == "postgresql"
    kwargs: dict[str, Any] = {"echo": False, "pool_pre_ping": True}
    connect_args: dict[str, Any] = {}

    if is_postgres:
        server_settings = {"jit": "off"}
        if settings.DB_APPLICATION_NAME:
            server_settings["application_name"] = settings.DB_APPLICATION_NAME
        connect_args["server_settings"] = server_settings
        connect_args["prepared_statement_cache_size"] = 0  # SQLAlchemy-level cache (unchanged)

        mode = settings.DB_SSL_MODE or url_ssl_mode or ""
        if mode:
            connect_args["ssl"] = _ssl_arg(mode, settings.DB_SSL_ROOT_CERT or url_root_cert or "")

        if settings.DB_PGBOUNCER_MODE:
            connect_args["statement_cache_size"] = 0  # asyncpg-level cache
            connect_args["prepared_statement_name_func"] = lambda: f"__asyncpg_{uuid.uuid4()}__"

    kwargs["connect_args"] = connect_args

    if not for_migrations and is_postgres:
        kwargs["pool_size"] = settings.DB_POOL_SIZE
        kwargs["max_overflow"] = settings.DB_MAX_OVERFLOW
        kwargs["pool_timeout"] = settings.DB_POOL_TIMEOUT_SECONDS
        kwargs["pool_recycle"] = settings.DB_POOL_RECYCLE_SECONDS

    return url.render_as_string(hide_password=False), kwargs
