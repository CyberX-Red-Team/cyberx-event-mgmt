"""A fake Keycloak Admin API for KeycloakSyncService tests (no real HTTP).

Patches only keycloak_sync_service._http_client so every Keycloak call goes to
an httpx.MockTransport; the test client (also an httpx.AsyncClient) is untouched.

Import the `keycloak` fixture into a test module to use it (pytest picks up
imported fixtures).
"""
import json
import uuid

import httpx
import pytest

from app.services import keycloak_sync_service

KEYCLOAK_URL = "https://keycloak.example.org"
REALM = "cyberx"
ADMIN = f"/admin/realms/{REALM}/users"


class FakeKeycloak:
    def __init__(self):
        self.users: dict[str, dict] = {}       # username -> {"id", "enabled", ...}
        self.healthy = True
        self.race_on_create = False            # POST /users answers 409 (someone else created it)
        self.calls: list[str] = []
        self.created: list[dict] = []          # JSON bodies of POST /users
        self.puts: list[tuple[str, dict]] = []  # (kc user id, JSON body) of PUT /users/{id}
        self.passwords: list[str] = []         # kc user ids whose password was reset

    def add_user(self, username: str, enabled: bool = True) -> str:
        kc_id = str(uuid.uuid4())
        self.users[username] = {"id": kc_id, "username": username, "enabled": enabled}
        return kc_id

    def by_id(self, kc_id: str) -> dict:
        return next(u for u in self.users.values() if u["id"] == kc_id)

    def enabled_puts(self) -> list[bool]:
        """`enabled` values sent by PUT /users/{id}, in order."""
        return [body["enabled"] for _, body in self.puts if "enabled" in body]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        if request.method == "GET" and path == f"/realms/{REALM}":
            return httpx.Response(200 if self.healthy else 503, json={"realm": REALM})
        if request.method == "POST" and path == f"/realms/{REALM}/protocol/openid-connect/token":
            return httpx.Response(200, json={"access_token": "t"})
        if request.method == "GET" and path == ADMIN:
            user = self.users.get(request.url.params.get("username"))
            return httpx.Response(200, json=[{"id": user["id"]}] if user else [])
        if request.method == "POST" and path == ADMIN:
            body = json.loads(request.content)
            self.created.append(body)
            if self.race_on_create:
                self.add_user(body["username"])
                return httpx.Response(409, json={"errorMessage": "User exists"})
            if body["username"] in self.users:
                return httpx.Response(409, json={"errorMessage": "User exists"})
            kc_id = self.add_user(body["username"], body.get("enabled", True))
            return httpx.Response(201, headers={"Location": f"{ADMIN}/{kc_id}"})
        if request.method == "PUT" and path.startswith(ADMIN + "/"):
            rest = path[len(ADMIN) + 1:].split("/")
            kc_id = rest[0]
            if len(rest) == 2 and rest[1] == "reset-password":
                self.passwords.append(kc_id)
                return httpx.Response(204)
            if len(rest) == 1:
                body = json.loads(request.content)
                self.puts.append((kc_id, body))
                if "enabled" in body:
                    self.by_id(kc_id)["enabled"] = body["enabled"]
                return httpx.Response(204)
        return httpx.Response(404)


@pytest.fixture
def keycloak(monkeypatch):
    """Keycloak sync configured (PASSWORD_SYNC_ENABLED + KEYCLOAK_URL) against a FakeKeycloak."""
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "KEYCLOAK_URL", KEYCLOAK_URL)
    monkeypatch.setattr(settings, "KEYCLOAK_REALM", REALM)
    monkeypatch.setattr(settings, "KEYCLOAK_USER_GROUPS", "")
    monkeypatch.setattr(settings, "PASSWORD_SYNC_ENABLED", True)
    fake = FakeKeycloak()
    monkeypatch.setattr(
        keycloak_sync_service, "_http_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(fake.handler), **kw),
    )
    return fake
