"""Database configuration and session management."""
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base
from app.config import get_settings
from app.db_engine import build_engine_options

settings = get_settings()


# Engine options (pool size, TLS, PgBouncer safety) come from DB_* settings;
# the defaults match the engine this module always created. See app/db_engine.py.
_engine_url, _engine_kwargs = build_engine_options(settings)
engine = create_async_engine(_engine_url, **_engine_kwargs)

# Create session factory
AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

# Base class for models
Base = declarative_base()


async def get_db() -> AsyncSession:
    """Dependency for getting database session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()
