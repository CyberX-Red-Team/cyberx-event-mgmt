/** Calling the portal's /api/internal/* endpoints from a Worker. */

export const INTERNAL_AUTH_HEADER = "X-Internal-Auth";

export interface PortalEnv {
  /** Service binding to the portal (edge/portal Worker). Preferred: no public hop. */
  PORTAL?: Fetcher;
  /** Fallback base URL, e.g. https://staging.events.cyberxredteam.org while still on Render. */
  PORTAL_URL?: string;
  INTERNAL_API_SECRET?: string;
}

export function portalRequest(env: PortalEnv, path: string, init: RequestInit = {}): Promise<Response> {
  if (!env.INTERNAL_API_SECRET) throw new Error("INTERNAL_API_SECRET is not configured");
  const headers = new Headers(init.headers);
  headers.set(INTERNAL_AUTH_HEADER, env.INTERNAL_API_SECRET);
  if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  if (env.PORTAL) {
    // Host is ignored by a service binding; it only has to be a valid URL.
    return env.PORTAL.fetch(new Request(`https://portal.internal${path}`, { ...init, headers }));
  }
  if (!env.PORTAL_URL) throw new Error("Neither PORTAL (service binding) nor PORTAL_URL is configured");
  return fetch(new URL(path, env.PORTAL_URL).toString(), { ...init, headers });
}

/** Structured log line (Workers Logs indexes JSON fields). */
export function log(level: "info" | "warn" | "error", msg: string, fields: Record<string, unknown> = {}): void {
  const line = JSON.stringify({ level, msg, ...fields });
  if (level === "error") console.error(line);
  else if (level === "warn") console.warn(line);
  else console.log(line);
}
