"""Discord role labels in the portal (#52, PR B): the admin page, label
colors, and the platform-role list the rule editor uses."""
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

DEV = "900000000000000002"


async def test_page_renders_for_admin_and_links_in_sidebar(authenticated_admin_client):
    resp = await authenticated_admin_client.get("/admin/discord-roles")
    assert resp.status_code == 200
    assert "Discord Roles" in resp.text
    users = await authenticated_admin_client.get("/admin/users")
    assert 'href="/admin/discord-roles"' in users.text
    assert "openBulkLabelModal" in users.text


async def test_page_forbidden_without_permission(authenticated_sponsor_client):
    resp = await authenticated_sponsor_client.get("/admin/discord-roles", follow_redirects=False)
    assert resp.status_code in (302, 303, 403)


async def test_color_set_validated_and_cleared(authenticated_admin_client):
    c = authenticated_admin_client
    bad = await c.post("/api/admin/discord-roles", json={"name": "Dev", "discord_role_id": DEV, "color": "red"})
    assert bad.status_code == 422
    resp = await c.post("/api/admin/discord-roles", json={"name": "Dev", "discord_role_id": DEV, "color": "#AABBCC"})
    assert resp.status_code == 201, resp.text
    rid = resp.json()["id"]
    assert resp.json()["color"] == "#aabbcc"
    cleared = await c.put(f"/api/admin/discord-roles/{rid}", json={"clear_color": True})
    assert cleared.json()["color"] is None
    listed = (await c.get("/api/admin/discord-roles")).json()["roles"]
    assert listed[0]["color"] is None


async def test_platform_roles_for_rule_editor(authenticated_admin_client, sponsor_role, invitee_role):
    resp = await authenticated_admin_client.get("/api/admin/discord-roles/platform-roles")
    assert resp.status_code == 200
    names = {r["name"] for r in resp.json()}
    assert {sponsor_role.name, invitee_role.name} <= names
    assert set(resp.json()[0]) == {"id", "name", "base_type"}


async def test_by_user_includes_color_and_scope(authenticated_admin_client, invitee_user):
    c = authenticated_admin_client
    rid = (await c.post("/api/admin/discord-roles", json={
        "name": "Lead", "discord_role_id": DEV, "scope": "persistent", "color": "#112233"})).json()["id"]
    await c.post(f"/api/admin/discord-roles/{rid}/assign", json={"user_ids": [invitee_user.id]})
    labels = (await c.get(f"/api/admin/discord-roles/by-user?user_ids={invitee_user.id}")).json()["labels"]
    assert labels[str(invitee_user.id)] == [{"id": rid, "name": "Lead", "color": "#112233", "scope": "persistent",
                                             "by_rule": False, "manual": True}]


async def test_rule_editor_has_label_condition_pickers(authenticated_admin_client):
    """#179: "Only if the user holds…" / "Unless the user holds…" in the rule editor."""
    resp = await authenticated_admin_client.get("/admin/discord-roles")
    assert resp.status_code == 200
    for marker in ("Only if the user holds", "Unless the user holds", 'id="fRequireLabels"', 'id="fExcludeLabels"',
                   "require_label_ids", "exclude_label_ids"):
        assert marker in resp.text, marker
