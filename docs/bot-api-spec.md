# CyberX Event Management — Bot API Specification

Base URL: `https://<platform-host>`

## Authentication

All endpoints require a Bearer token in the `Authorization` header:

```
Authorization: Bearer <api_key>
```

API keys are created in the admin UI under **Settings > Service API Keys**. Each key has scopes that control which endpoints it can access. Keys are SHA-256 hashed in the database — the plaintext is shown once at creation.

Keys use the format `cxk_<random>` (e.g., `cxk_Ab3xQ7...`).

---

## Endpoints

### POST /api/bot/verify

**Scope required:** `bot.verify`

Link a Discord user to a platform user using their unique invite code. Participants find their invite code in the portal UI as a copyable `!verify <code>` command, which they paste in the `#verify` channel.

#### Request

```json
{
    "invite_code": "abc123xyz",
    "discord_id": "123456789012345678",
    "discord_username": "user#1234"
}
```

| Field | Type | Required | Description |
|---|---|---|---|
| `invite_code` | string | yes | The participant's unique Discord invite code (from their portal) |
| `discord_id` | string | yes | Discord user snowflake ID |
| `discord_username` | string | no | Discord username (stored for display purposes) |

#### Response `200 OK`

```json
{
    "linked": true,
    "user_email": "participant@example.com",
    "user_name": "John Doe",
    "message": "Discord account linked successfully"
}
```

#### Errors

| Status | Detail | Cause |
|---|---|---|
| `404` | `"Invalid invite code"` | No participation record matches the invite code |
| `404` | `"User not found"` | Participation exists but user record is missing (data integrity issue) |
| `409` | `"This account is already linked to a different Discord user"` | The platform user is already linked to a different Discord snowflake ID |
| `410` | `"This invite code has already been used"` | The invite code is one-time use and has already been consumed |

#### Notes

- **Invite codes are one-time use.** Once verified, the code is marked as used and cannot be reused.
- The invite code comes from `EventParticipation.discord_invite_code` — it is per-event, per-user.
- The `discord_username` field is optional but recommended for admin display purposes.

---

### GET /api/bot/user/{discord_id}

**Scope required:** `bot.lookup`

Look up a platform user by their Discord snowflake ID. Returns their profile, dynamic role, and current event participation status. This is the primary endpoint for auto-role assignment.

#### Path Parameters

| Parameter | Type | Description |
|---|---|---|
| `discord_id` | string | Discord user snowflake ID (e.g., `"123456789012345678"`) |

#### Response `200 OK`

```json
{
    "user_id": 42,
    "email": "participant@example.com",
    "first_name": "John",
    "last_name": "Doe",
    "discord_id": "123456789012345678",
    "discord_username": "johndoe",
    "role": {
        "base_type": "sponsor",
        "role_name": "Event Staff",
        "role_slug": "event-staff"
    },
    "participation": {
        "event_name": "CyberX 2026",
        "event_year": 2026,
        "status": "confirmed"
    }
}
```

#### Response Fields

| Field | Type | Description |
|---|---|---|
| `user_id` | int | Platform user ID |
| `email` | string | User's email address |
| `first_name` | string | First name |
| `last_name` | string | Last name |
| `discord_id` | string \| null | Discord snowflake ID |
| `discord_username` | string \| null | Discord username |
| `role` | object | Role information (see below) |
| `participation` | object \| null | Current event participation (null if no active event) |

**`role` object:**

| Field | Type | Description |
|---|---|---|
| `base_type` | string | Base access tier: `"admin"`, `"sponsor"`, or `"invitee"` |
| `role_name` | string \| null | Dynamic role display name (e.g., `"Event Staff"`, `"Red Team Lead"`) |
| `role_slug` | string \| null | Dynamic role slug (e.g., `"event-staff"`, `"red-team-lead"`) |

**`participation` object:**

| Field | Type | Description |
|---|---|---|
| `event_name` | string | Active event name |
| `event_year` | int | Active event year |
| `status` | string \| null | Participation status (see values below), null if user has no participation record for this event |

**Participation status values:**

| Value | Meaning |
|---|---|
| `"invited"` | Invitation sent, awaiting response |
| `"confirmed"` | User confirmed attendance |
| `"declined"` | User declined |
| `"no_response"` | No response received |
| `null` | User exists but has no participation record for the active event |

#### Errors

| Status | Detail | Cause |
|---|---|---|
| `404` | `"No linked user found for this Discord ID"` | No user has this Discord ID linked (user may need to `/verify` first) |

---

### PATCH /api/bot/user/{discord_id}

**Scope required:** `bot.update`

Update a platform user's Discord-related fields. Useful for keeping Discord usernames in sync when users change their display name.

#### Path Parameters

| Parameter | Type | Description |
|---|---|---|
| `discord_id` | string | Discord user snowflake ID (e.g., `"123456789012345678"`) |

#### Request

```json
{
    "discord_username": "new_username"
}
```

| Field | Type | Required | Description |
|---|---|---|---|
| `discord_username` | string | no | Updated Discord username |

All fields are optional — only provided fields are updated.

#### Response `200 OK`

```json
{
    "updated": true,
    "user_id": 42,
    "message": "User updated successfully"
}
```

#### Errors

| Status | Detail | Cause |
|---|---|---|
| `404` | `"No linked user found for this Discord ID"` | No user has this Discord ID linked |

---

### POST /api/bot/admin-link

**Scope required:** `bot.admin_link`

Admin override to link a Discord user to a platform user, bypassing the invite code flow. Looks up the user by email or user ID and directly sets their Discord identity. Overwrites any existing Discord link on the user.

#### Request

```json
{
    "email": "participant@example.com",
    "discord_id": "123456789012345678",
    "discord_username": "user"
}
```

Either `email` or `user_id` must be provided (not both required):

| Field | Type | Required | Description |
|---|---|---|---|
| `email` | string | one of email/user_id | Platform user's email address |
| `user_id` | int | one of email/user_id | Platform user's ID |
| `discord_id` | string | yes | Discord user snowflake ID |
| `discord_username` | string | no | Discord username (for display) |

#### Response `200 OK`

```json
{
    "linked": true,
    "user_id": 42,
    "user_email": "participant@example.com",
    "user_name": "John Doe",
    "message": "Discord account linked successfully (admin override)"
}
```

#### Errors

| Status | Detail | Cause |
|---|---|---|
| `400` | `"Either 'email' or 'user_id' is required"` | Neither identifier was provided |
| `404` | `"User not found"` | No user matches the email or user_id |

#### Notes

- This endpoint **overwrites** any existing Discord link on the user, unlike `/verify` which rejects conflicts.
- Does **not** consume or require an invite code.
- Intended for admin/staff use when a participant can't complete the normal `!verify` flow.

---

## Archive lifecycle endpoints

These power cleanup after an event is archived. They are polled/called by the bot, never by users.

### GET /api/bot/invites/pending-revocation

**Scope required:** `bot.manage_invites`

Returns unused Discord invites on **archived** events, or on **suspended** participations (for example a participant under 18 whose guardian consent was withdrawn), where `discord_invite_code IS NOT NULL AND discord_verified_at IS NULL`, that the bot should revoke via Discord's `DELETE /invites/{code}`. Used invites are nulled by the platform on archive and never appear here.

It also lists codes an admin **reset** replaced (any event), with `generated_at: null`, until the bot reports them revoked.

#### Response `200 OK`

```json
[
  {
    "event_id": 2,
    "event_year": 2026,
    "participation_id": 1234,
    "invite_code": "abCdEf",
    "generated_at": "2026-05-01T12:00:00Z"
  }
]
```

### POST /api/bot/invites/{invite_code}/revoked

**Scope required:** `bot.manage_invites`

Bot callback after it has revoked the invite on Discord (or confirmed a 404). The platform nulls `EventParticipation.discord_invite_code` and writes a `DISCORD_INVITE_REVOKED` audit row. For a code replaced by an admin reset, the platform records the revocation and keeps the code, so a late `/invites/created` report of it is refused. Returns `404` if no participation holds that code.

## Invite creation endpoints

Cipherbot creates every participant invite; the portal holds no Discord token. Accepting an invitation (with `DISCORD_INVITE_ENABLED`, a `discord_channel_id` on the event and the `discord.view` permission), or an admin reset, sets `discord_invite_requested_at` on the participation.

### GET /api/bot/invites/pending-creation

**Scope required:** `bot.manage_invites`

Participations that need an invite: `discord_invite_requested_at IS NOT NULL`, `discord_invite_code IS NULL`, the event not archived and with a `discord_channel_id`, the participation not suspended. Oldest request first, at most 100 per call.

```json
[
  {"participation_id": 812, "event_id": 3, "event_year": 2027, "channel_id": "1234567890", "requested_at": "2027-02-01T18:00:00Z"}
]
```

The bot creates the invite with `POST /channels/{channel_id}/invites` and `{"max_uses": 1, "unique": true, "max_age": 0}`.

### POST /api/bot/invites/created

**Scope required:** `bot.manage_invites`

```json
{"participation_id": 812, "invite_code": "abc123", "channel_id": "1234567890"}
```

| Status | Meaning | Bot action |
|--------|---------|------------|
| `200 {"stored": true}` | Stored (committed before the response). Also returned for a re-sent code the participation already stores, whatever has changed since. | Done |
| `409 {"detail", "reason": "already_has_invite"}` | The participation stores a different code. Not stored. | Delete the invite |
| `409 {"detail", "reason": "no_longer_eligible"}` | No longer requested, suspended, event archived or channel changed, or the code was replaced by an admin reset. Not stored. | Delete the invite |
| `404` | Unknown participation. Not stored. | Delete the invite |

Any other status (401/403/422/5xx) is not a definite answer: the bot keeps the invite and re-sends the same report.

On success the platform sets `discord_invite_code` and `discord_invite_generated_at`, clears `discord_invite_used_at` and the request marker, and writes a `DISCORD_INVITE_CREATED` audit row in the same transaction.

---

### GET /api/bot/verified-roster

**Scope required:** `bot.manage_roles`

Returns the snowflake IDs that **should** currently hold the verified Discord role: users linked to Discord who have verified (`discord_verified_at`) for the currently **active** event. The bot reconciles the verified role against this set — removing it from anyone holding it who isn't listed (and optionally adding it to listed members who lack it).

#### Response `200 OK`

```json
{
  "active_event": { "id": 3, "year": 2027, "name": "CyberX 2027" },
  "verified_discord_ids": ["111111111111111111", "222222222222222222"],
  "count": 2
}
```

#### Notes

- **Between seasons** (no active event), `active_event` is `null` and `verified_discord_ids` is `[]`. The bot treats this as a legitimate signal to clear the verified role for everyone — this is how roles are torn down after an archive once the old event is no longer active.
- A **non-200** response must **not** be treated as an empty roster. The bot skips reconciliation on any error so a transient outage can't strip every verified member.
- **Cloudflare safety:** the bot throttles role edits and caps changes per cycle, spreading a large end-of-season sweep across cycles to stay under Discord's edge rate limit (error 1015). Reconciliation is eventually-consistent, not real-time.
- Returning participants keep the role automatically: once they re-verify for the new active event they appear on the roster, so they're never stripped.

---

### GET /api/bot/role-roster

**Scope required:** `bot.manage_roles`

Returns the Discord role IDs each linked, active user **should** hold, for the Discord roles the platform manages (#52). This replaces the bot's `ROLE_MAP` and the add-only role mapping at `/verify`.

Platform-managed Discord roles are **labels**, defined by admins in the portal. They are separate from platform permission roles (admin, sponsor, invitee, custom roles), and a user can hold several. A user holds a label when either:

- **its rule matches them.** The fields that are set must all match:
  - participation status for the active event (`confirmed`, `invited`, `declined`, `no_response`);
  - participation status for **any** event, past (archived included) or current. Use this for a role that should last between events, such as a baseline server role ("confirmed for any event");
  - verified (`/verify`) for the active event;
  - holds one of the given platform roles;
  - holds at least one of the given other labels, and/or holds none of another set of labels (for example, `@hacker` unless the user holds `@developer`). "Holds" means that label's final membership. These conditions only filter rule matches, so a hand assignment always counts;
- **or an admin assigned it by hand.** For an *event* label, the assignment is for the active event only. For a *persistent* label, it lasts until removed.

Deactivated users hold no labels. Inactive labels aren't managed.

#### Response `200 OK`

```json
{
  "generated_at": "2027-07-01T12:00:00Z",
  "active_event": { "id": 3, "year": 2027, "name": "CyberX 2027" },
  "managed_role_ids": ["900000000000000001", "900000000000000002"],
  "members": [
    { "discord_id": "111111111111111111", "role_ids": ["900000000000000001", "900000000000000002"] },
    { "discord_id": "222222222222222222", "role_ids": ["900000000000000001"] }
  ],
  "count": 2
}
```

#### Reconciliation

For each role in `managed_role_ids`:
- add it to listed members whose `role_ids` include it;
- remove it from every other guild member.

Never add or remove a Discord role that isn't in `managed_role_ids`. A member missing from `members` should hold none of the managed roles.

#### Notes

- **Between seasons** (no active event), event labels and rules on the active event's status or verification match nobody. The bot removes those roles. Persistent labels stay, and so do labels whose rule only uses any-event status or platform roles. This is expected, not an error.
- A **non-200** response must **not** be treated as an empty roster. Skip reconciliation on any error, as with `verified-roster`.
- Deleting a label in the portal removes it from `managed_role_ids`, and the bot then leaves that Discord role as it is. To take a role off everyone, remove the label's rule and assignments first and let one reconcile cycle run.
- **Cloudflare safety:** throttle role edits and cap changes per cycle, as for the verified role.
- Each environment has its own labels. Staging (Decipher) and production (Cipherbot) point at different guilds.

---

### GET /api/bot/linked-roster

**Scope required:** `bot.manage_roles`

Returns the Discord IDs (`snowflake_id`) of every **active** user linked to a portal account, across all events and roles. It isn't limited to the active event. The bot's `/prune` uses it to find guild members who aren't linked to an active portal account.

#### Response `200 OK`

```json
{
  "generated_at": "2027-07-01T12:00:00Z",
  "discord_ids": ["111111111111111111", "222222222222222222"],
  "count": 2
}
```

IDs are unique and sorted.

#### Notes

- Deactivated users are left out, so the bot counts them as unlinked. Deleted users have no account and aren't listed.
- An admin **invite regeneration** (`POST /api/admin/participants/{id}/regenerate-discord-invite`) clears the user's link. They're unlisted until they `/verify` again, even though they may have been in the guild for a long time. A prune run in that window would count them as unlinked.
- A **non-200** response must **not** be treated as an empty list. On any error, don't prune: an empty list would make every member look unlinked.
- Each environment has its own accounts. Staging (Decipher) and production (Cipherbot) point at different guilds.

---

### POST /api/bot/member-left

**Scope required:** `bot.update`

The bot reports that a member left the guild. The portal records it on the linked user, and their portal shows "You left the Discord server" with a **Rejoin Discord** button instead of "Discord Linked". The link itself is kept, so on rejoining they get their roles back (role reconcile, verified role) without another `/verify`.

```json
{"discord_id": "111111111111111111", "reason": "left"}
```

`reason` is one of `left` (default), `kicked`, `pruned` (sent by `/prune`), or `banned` (no Rejoin button is offered).

#### Response `200 OK`

```json
{"recorded": true}
```

`recorded: false` means no portal account is linked to that Discord ID: nothing to do, don't retry.

#### Notes

- Idempotent. A repeat report keeps the first leave time and updates the reason (for example `left` followed by `banned`).
- Send it from the member-remove handler (and from `/prune` with `pruned`). Any other status (401/403/422/5xx) can be retried or logged; it must never block the handler.

---

### POST /api/bot/member-joined

**Scope required:** `bot.update`

The bot reports that a member joined the guild. Clears a recorded leave for the linked user, so their portal shows "Discord Linked" again.

```json
{"discord_id": "111111111111111111"}
```

#### Response `200 OK`

```json
{"recorded": true}
```

`recorded: false` when no portal account is linked to that Discord ID (a new member who hasn't verified yet).

#### Notes

- Send it from the member-join handler for every member; the portal ignores unlinked IDs.
- A successful `/verify` and an admin invite regeneration also clear a recorded leave.
- **Rejoining:** the participant's Rejoin button requests a new invite through the usual flow (`/invites/pending-creation` → `/invites/created`). The used invite is queued in `/invites/pending-revocation` like an admin reset (Discord answers 404; report it revoked as usual).

---

## Common Error Responses

All errors return JSON with a `detail` field:

```json
{
    "detail": "Error message here"
}
```

| Status | Cause |
|---|---|
| `401` | Missing/invalid `Authorization` header or expired API key |
| `403` | API key does not have the required scope |
| `404` | Resource not found |
| `409` | Conflict (e.g., account already linked to different Discord user) |
| `503` | Bot API not configured (no API keys exist and `BOT_API_KEY` env var not set) |
