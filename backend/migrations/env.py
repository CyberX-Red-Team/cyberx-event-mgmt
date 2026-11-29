"""Alembic environment configuration for async SQLAlchemy."""
import asyncio
import sys
from pathlib import Path
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# Add parent directory to path to import app modules
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Import config and models
from app.config import get_settings
from app.database import Base
from app.models import (
    User, VPNCredential, Session, AuditLog, EmailEvent, VPNRequest,
    CloudInitTemplate, Instance, LicenseProduct, LicenseToken, LicenseSlot,
    Redirector, StreamConfig,
)

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Get database URL from environment
settings = get_settings()
# Escape % characters for ConfigParser (% is used for interpolation in INI files)
# URL-encoded characters like %40 need to be escaped as %%40
escaped_url = settings.async_database_url.replace('%', '%%')
config.set_main_option("sqlalchemy.url", escaped_url)

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run migrations with the given connection."""
    context.configure(connection=connection, target_metadata=target_metadata)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode with async engine."""
    # Get configuration and add pgbouncer-compatible connect_args
    configuration = config.get_section(config.config_ini_section, {})

    # TLS / PgBouncer options shared with the app (app/db_engine.py). The URL
    # from build_engine_options has sslmode/sslrootcert stripped (asyncpg
    # rejects them) and turned into connect_args["ssl"].
    from app.db_engine import build_engine_options
    url, engine_kwargs = build_engine_options(settings, for_migrations=True)
    configuration["sqlalchemy.url"] = url

    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=engine_kwargs["connect_args"],
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
