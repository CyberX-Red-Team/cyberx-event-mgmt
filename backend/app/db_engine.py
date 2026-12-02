"""Engine options shared by the app, the instance-sync scheduler and Alembic.

Defaults reproduce the engine this app always used (pool 20 + 50 overflow,
pre-ping, JIT off, SQLAlchemy's prepared-statement cache off). The DB_*
settings make it suitable for PlanetScale Postgres:

* TLS: ``DB_SSL_MODE=verify-full`` verifies the server certificate and
  hostname (``DB_SSL_ROOT_CERT`` or the system trust store).
* ``sslmode``/``sslrootcert``/``sslnegotiation`` in DATABASE_URL (PlanetScale
  hands out ``sslmode=verify-full&sslrootcert=system&sslnegotiation=direct``)
  are translated into asyncpg's ``ssl`` and ``direct_tls`` arguments.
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

_SSL_QUERY_KEYS = ("sslmode", "sslrootcert", "sslnegotiation")


def _ssl_arg(mode: str, root_cert: str) -> Any:
    mode = mode.lower()
    if mode in ("disable",):
        return False
    if mode in ("allow", "prefer", "require"):
        # Encrypted, certificate not verified (libpq semantics for "require").
        return mode
    if mode in ("verify-ca", "verify-full"):
        # libpq's sslrootcert=system means "use the OS trust store" (PlanetScale's
        # connection strings use it); create_default_context does that with cafile=None.
        cafile = None if root_cert in ("", "system") else root_cert
        ctx = ssl_lib.create_default_context(cafile=cafile)
        ctx.check_hostname = mode == "verify-full"
        ctx.verify_mode = ssl_lib.CERT_REQUIRED
        return ctx
    raise ValueError(f"Unsupported DB_SSL_MODE: {mode!r}")


def build_engine_options(settings, *, for_migrations: bool = False) -> tuple[str, dict[str, Any]]:
    """Return ``(url, create_async_engine kwargs)`` for the configured database."""
    url = make_url(settings.async_database_url)
    def _last(key):
        v = url.query.get(key)
        return v[-1] if isinstance(v, tuple) else v

    url_ssl_mode = _last("sslmode")
    url_root_cert = _last("sslrootcert")
    url_negotiation = _last("sslnegotiation")
    if any(k in url.query for k in _SSL_QUERY_KEYS):
        url = url.difference_update_query(_SSL_QUERY_KEYS)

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
            # libpq's sslnegotiation=direct (TLS without the SSLRequest round trip,
            # as in PlanetScale's connection strings) is asyncpg's direct_tls.
            # Postgres 17+ requires ALPN "postgresql" on a direct TLS connection
            # and closes it otherwise; libpq sends it, asyncpg doesn't, so set it
            # on the context (building one for allow/prefer/require).
            if (url_negotiation or "").lower() == "direct" and connect_args["ssl"] is not False:
                ctx = connect_args["ssl"]
                if not isinstance(ctx, ssl_lib.SSLContext):
                    ctx = ssl_lib.create_default_context()
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl_lib.CERT_NONE
                ctx.set_alpn_protocols(["postgresql"])
                connect_args["ssl"] = ctx
                connect_args["direct_tls"] = True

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
