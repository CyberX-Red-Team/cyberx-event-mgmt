"""CSRF middleware (#32): signature-only tokens, session-lifetime cookie, rotation at login/logout.

Runs the real middleware on a tiny Starlette app (no DB, no conftest CSRF bypass).
"""
import time
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from itsdangerous import TimestampSigner
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.middleware.csrf import CSRFMiddleware

SECRET = "unit-test-csrf-secret"
BASE = "http://test"


async def _ok(request):
    return JSONResponse({"ok": True})


async def _login(request):
    resp = JSONResponse({"ok": True})
    resp.set_cookie("session_token", "new-session", httponly=True, max_age=86400, path="/")
    return resp


async def _logout(request):
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("session_token", path="/")
    return resp


def _app():
    app = Starlette(routes=[
        Route("/page", _ok, methods=["GET"]),
        Route("/action", _ok, methods=["POST", "PUT", "PATCH", "DELETE"]),
        Route("/login", _login, methods=["POST"]),
        Route("/logout", _logout, methods=["POST"]),
        Route("/hook", _ok, methods=["POST"]),
    ])
    app.add_middleware(CSRFMiddleware, secret_key=SECRET, exempt_urls=["/hook"],
                       cookie_secure=False, session_cookie_name="session_token")
    return app


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url=BASE) as c:
        yield c


def _csrf_set_cookies(resp):
    return [v for v in resp.headers.get_list("set-cookie") if v.startswith("csrf_token=")]


def _token(resp):
    (cookie,) = _csrf_set_cookies(resp)
    return cookie.split(";", 1)[0].split("=", 1)[1]


def _mw():
    return CSRFMiddleware(app=None, secret_key=SECRET)


async def _fresh_token(client):
    client.cookies.clear()
    r = await client.get("/page")
    return _token(r)


async def _post(client, path, token, header=None):
    client.cookies.clear()
    return await client.post(path, cookies={"csrf_token": token},
                             headers={"X-CSRF-Token": token if header is None else header})


# --------------------------------------------------------------------------- cookie

async def test_first_get_sets_session_cookie_without_max_age(client):
    r = await client.get("/page")
    (cookie,) = _csrf_set_cookies(r)
    attrs = cookie.lower()
    assert "max-age" not in attrs and "expires" not in attrs  # browser-session cookie
    assert "path=/" in attrs and "samesite=lax" in attrs


async def test_existing_valid_cookie_is_not_reissued(client):
    token = await _fresh_token(client)
    client.cookies.clear()
    r = await client.get("/page", cookies={"csrf_token": token})
    assert _csrf_set_cookies(r) == []


# --------------------------------------------------------------------------- validation

async def test_old_token_is_still_accepted(client):
    """A token signed 48 h ago passes: no age limit (the bug in #32)."""
    with patch.object(TimestampSigner, "get_timestamp", return_value=int(time.time()) - 48 * 3600):
        old = _mw()._generate_token()
    r = await _post(client, "/action", old)
    assert r.status_code == 200, r.text
    assert _csrf_set_cookies(r) == []  # not treated as expired, so no new cookie


def test_validate_has_no_age_limit():
    mw = _mw()
    with patch.object(TimestampSigner, "get_timestamp", return_value=int(time.time()) - 365 * 86400):
        ancient = mw._generate_token()
    assert mw._validate_token(ancient)


async def test_tampered_token_rejected(client):
    token = await _fresh_token(client)
    tampered = token[:-2] + ("AA" if not token.endswith("AA") else "BB")
    r = await _post(client, "/action", tampered)
    assert r.status_code == 403
    assert "csrf" in r.json()["detail"].lower()


async def test_token_from_other_secret_rejected(client):
    other = CSRFMiddleware(app=None, secret_key="another-secret")._generate_token()
    r = await _post(client, "/action", other)
    assert r.status_code == 403
    assert len(_csrf_set_cookies(r)) == 1  # invalid cookie replaced, so the client can retry


async def test_header_must_match_cookie(client):
    a = await _fresh_token(client)
    b = await _fresh_token(client)
    r = await _post(client, "/action", a, header=b)
    assert r.status_code == 403
    assert r.json()["detail"] == "CSRF token mismatch"


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
async def test_missing_header_rejected(client, method):
    token = await _fresh_token(client)
    client.cookies.clear()
    r = await getattr(client, method)("/action", cookies={"csrf_token": token})
    assert r.status_code == 403
    assert r.json()["detail"] == "CSRF token missing"


async def test_no_cookie_gets_403_and_new_cookie_then_retry_succeeds(client):
    client.cookies.clear()
    r = await client.post("/action", headers={"X-CSRF-Token": ""})
    assert r.status_code == 403
    token = _token(r)
    # What csrfFetch does: read the new cookie and retry once.
    r2 = await _post(client, "/action", token)
    assert r2.status_code == 200


async def test_exempt_path_skips_check(client):
    client.cookies.clear()
    r = await client.post("/hook")
    assert r.status_code == 200


# --------------------------------------------------------------------------- rotation

@pytest.mark.parametrize("path", ["/login", "/logout"])
async def test_login_and_logout_rotate_token(client, path):
    token = await _fresh_token(client)
    r = await _post(client, path, token)
    assert r.status_code == 200, r.text
    new = _token(r)
    assert new != token
    assert _mw()._validate_token(new)
    # The session cookie header is untouched.
    assert any(v.startswith("session_token=") for v in r.headers.get_list("set-cookie"))
    # The new token works for the next request.
    assert (await _post(client, "/action", new)).status_code == 200


async def test_ordinary_responses_do_not_rotate(client):
    token = await _fresh_token(client)
    r = await _post(client, "/action", token)
    assert r.status_code == 200
    assert _csrf_set_cookies(r) == []
