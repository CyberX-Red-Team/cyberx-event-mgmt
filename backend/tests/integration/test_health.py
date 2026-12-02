"""/health reports version, deployed commit and database reachability; /health/ready enforces the database."""
import pytest

import app.database as database
import app.main as main
from app.version import VERSION


pytestmark = [pytest.mark.integration]


@pytest.fixture(autouse=True)
def health_db(async_engine, monkeypatch):
    """Point the database check at the test engine, with an empty cache per test."""
    monkeypatch.setattr(database, "engine", async_engine)
    monkeypatch.setattr(main, "_db_status_cache", None)


class _BrokenEngine:
    def connect(self):
        raise ConnectionRefusedError("database down")


@pytest.mark.asyncio
async def test_health_reports_version_short_commit_and_database(client, monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "0123456789abcdef0123456789abcdef01234567")
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "healthy", "version": VERSION, "commit": "0123456", "database": "ok"}


@pytest.mark.asyncio
async def test_health_commit_from_git_commit_var(client, monkeypatch):
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    monkeypatch.setenv("GIT_COMMIT", "fedcba9876543210")
    assert (await client.get("/health")).json()["commit"] == "fedcba9"


@pytest.mark.asyncio
async def test_health_without_commit_says_unknown(client, monkeypatch):
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    monkeypatch.delenv("GIT_COMMIT", raising=False)
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["commit"] == "unknown"
    assert response.json()["status"] == "healthy"


@pytest.mark.asyncio
async def test_health_stays_200_when_database_unreachable(client, monkeypatch):
    """The container supervisor waits for /health: a DB blip must not block startup."""
    monkeypatch.setattr(database, "engine", _BrokenEngine())
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["database"] == "unreachable"


@pytest.mark.asyncio
async def test_ready_is_503_when_database_unreachable(client, monkeypatch):
    monkeypatch.setattr(database, "engine", _BrokenEngine())
    response = await client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not ready", "database": "unreachable"}


@pytest.mark.asyncio
async def test_ready_is_200_when_database_answers(client):
    response = await client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": "ok"}


@pytest.mark.asyncio
async def test_database_status_is_cached(client, monkeypatch):
    assert (await client.get("/health")).json()["database"] == "ok"
    monkeypatch.setattr(database, "engine", _BrokenEngine())
    # Within the TTL the cached answer is reused (no new database round trip).
    assert (await client.get("/health")).json()["database"] == "ok"
    monkeypatch.setattr(main, "_db_status_cache", None)
    assert (await client.get("/health")).json()["database"] == "unreachable"
