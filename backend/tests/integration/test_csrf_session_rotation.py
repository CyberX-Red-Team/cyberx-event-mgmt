"""The real login and logout routes get a new CSRF token (#32).

The shared `client` fixture disables the CSRF *check*, but rotation is still
done by the middleware on every response that sets or clears session_token.
"""
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _csrf(resp):
    values = [v for v in resp.headers.get_list("set-cookie") if v.startswith("csrf_token=")]
    assert len(values) == 1, resp.headers.get_list("set-cookie")
    assert "max-age" not in values[0].lower()  # browser-session cookie
    return values[0].split(";", 1)[0].split("=", 1)[1]


async def test_login_and_logout_issue_new_csrf_token(client, admin_user):
    first = _csrf(await client.get("/login"))

    r = await client.post("/api/auth/login", json={"username": admin_user.email, "password": "admin123"},
                          headers={"X-CSRF-Token": first})
    assert r.status_code == 200, r.text
    after_login = _csrf(r)
    assert after_login != first

    client.cookies.set("session_token", r.cookies.get("session_token"))
    r = await client.post("/api/auth/logout", headers={"X-CSRF-Token": after_login})
    assert r.status_code == 200, r.text
    assert _csrf(r) not in (first, after_login)


async def test_failed_login_keeps_token(client, admin_user):
    first = _csrf(await client.get("/login"))
    r = await client.post("/api/auth/login", json={"username": admin_user.email, "password": "wrong"},
                          headers={"X-CSRF-Token": first})
    assert r.status_code == 401
    assert not [v for v in r.headers.get_list("set-cookie") if v.startswith("csrf_token=")]
