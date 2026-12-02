/**
 * Read-only session check against Postgres via Hyperdrive.
 *
 * Reads only sessions + users (no encrypted columns); ENCRYPTION_KEY never
 * reaches this Worker. Used where answering at the edge saves a container
 * round trip (e.g. gating /dl/* to signed-in users, or showing admins a
 * richer maintenance page). The portal remains the authority: it re-checks
 * the session on every proxied request.
 *
 * Note: sessions.session_token is stored in plaintext today (risk noted in
 * docs/CLOUDFLARE_MIGRATION.md); this lookup matches that format.
 */

export interface SessionInfo {
  userId: number;
  role: string | null;
}

export interface SessionQuery {
  (token: string): Promise<Array<{ user_id: number; role: string | null }>>;
}

export function readSessionCookie(request: Request, name = "session_token"): string | null {
  const cookie = request.headers.get("Cookie") ?? "";
  for (const part of cookie.split(";")) {
    const [k, ...v] = part.trim().split("=");
    if (k === name) return v.join("=") || null;
  }
  return null;
}

export async function validateSession(token: string | null, query: SessionQuery): Promise<SessionInfo | null> {
  if (!token || token.length > 255) return null;
  const rows = await query(token);
  const row = rows[0];
  return row ? { userId: row.user_id, role: row.role } : null;
}

/** The production query (postgres.js tagged template). */
export const SESSION_SQL = `
  SELECT s.user_id, u.role
  FROM sessions s JOIN users u ON u.id = s.user_id
  WHERE s.session_token = $1 AND s.is_active AND s.expires_at > now() AND u.is_active
  LIMIT 1`;
