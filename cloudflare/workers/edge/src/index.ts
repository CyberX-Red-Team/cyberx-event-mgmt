/**
 * Edge Worker for events.cyberxredteam.org (always on).
 *
 *   /api/internal/*      → 404. Only the cron/consumer Workers reach these,
 *                          through their own service binding to the portal.
 *   /dl/*                → signed R2 downloads (downloads.ts)
 *   /static/*            → Workers Static Assets (frontend/static)
 *   POST login/reset     → rate-limited per client IP, then proxied
 *   everything else      → portal container (service binding PORTAL)
 *
 * The portal is unhealthy (fetch throws, or 502/503/504) or
 * MAINTENANCE_MODE="true" → maintenance page (maintenance.ts).
 *
 * The webhooks Worker owns /api/webhooks/sendgrid and /api/webhooks/keycloak
 * through more specific routes, so they never pass through here.
 */
import { log } from "../../../packages/shared/src";
import { handleDownload, type DownloadEnv } from "./downloads";
import { maintenanceResponse } from "./maintenance";

export interface Env extends DownloadEnv {
  PORTAL: Fetcher;
  ASSETS?: Fetcher;
  LOGIN_RATE_LIMITER?: RateLimit;
  HYPERDRIVE?: Hyperdrive;
  MAINTENANCE_MODE?: string;
}

/** Credential-guessing targets. The portal has its own in-process limiter too. */
export const RATE_LIMITED_POSTS = new Set([
  "/api/auth/login",
  "/api/auth/password/reset/request",
  "/api/auth/password/reset/complete",
]);

const UPSTREAM_DOWN = new Set([502, 503, 504]);

export function clientIp(request: Request): string {
  return request.headers.get("CF-Connecting-IP") ?? "unknown";
}

/** Forward to the portal with the real client IP (uvicorn runs with --proxy-headers). */
export function toPortalRequest(request: Request): Request {
  const headers = new Headers(request.headers);
  headers.set("X-Forwarded-For", clientIp(request));
  headers.set("X-Forwarded-Proto", "https");
  headers.set("X-Forwarded-Host", new URL(request.url).host);
  return new Request(request, { headers });
}

/**
 * The path as the app will route it. uvicorn percent-decodes the path
 * (including %2F) before Starlette matches routes, so checks on the raw
 * pathname could be bypassed with /api/auth/%6Cogin or /api/%69nternal/...
 * Repeated slashes are collapsed too (only ever makes the checks stricter).
 * Returns null when the path doesn't decode cleanly.
 */
export function routingPath(pathname: string): string | null {
  let decoded: string;
  try {
    decoded = decodeURIComponent(pathname);
  } catch {
    return null;
  }
  return decoded.replace(/\/{2,}/g, "/");
}

const json404 = () =>
  new Response(JSON.stringify({ detail: "Not Found" }), { status: 404, headers: { "Content-Type": "application/json" } });

export async function handle(request: Request, env: Env): Promise<Response> {
  const url = new URL(request.url);
  const path = routingPath(url.pathname);
  if (path === null) {
    return new Response(JSON.stringify({ detail: "Bad request path" }), { status: 400, headers: { "Content-Type": "application/json" } });
  }

  if (path.startsWith("/api/internal/") || path === "/api/internal") return json404();
  // Signed links are always minted with a plain /dl/ prefix.
  if (url.pathname.startsWith("/dl/")) return handleDownload(request, env);

  if (url.pathname.startsWith("/static/") && env.ASSETS) {
    const assetUrl = new URL(request.url);
    assetUrl.pathname = url.pathname.slice("/static".length);
    const asset = await env.ASSETS.fetch(new Request(assetUrl, request));
    if (asset.status !== 404) return asset;
    // Fall through: the portal also mounts /static.
  }

  if (env.MAINTENANCE_MODE === "true" && path !== "/health") return maintenanceResponse(request);

  if (request.method === "POST" && RATE_LIMITED_POSTS.has(path) && env.LOGIN_RATE_LIMITER) {
    const { success } = await env.LOGIN_RATE_LIMITER.limit({ key: `${path}:${clientIp(request)}` });
    if (!success) {
      return new Response(JSON.stringify({ detail: "Too many attempts. Please wait a minute and try again." }), {
        status: 429,
        headers: { "Content-Type": "application/json", "Retry-After": "60" },
      });
    }
  }

  try {
    const resp = await env.PORTAL.fetch(toPortalRequest(request));
    if (UPSTREAM_DOWN.has(resp.status) && !resp.headers.has("X-CyberX-App")) {
      // Not from the app itself (the container or its proxy is down).
      log("warn", "portal unavailable", { status: resp.status, path });
      return maintenanceResponse(request);
    }
    return resp;
  } catch (err) {
    log("error", "portal fetch failed", { path, error: String(err) });
    return maintenanceResponse(request);
  }
}

export default {
  fetch: (request, env) => handle(request, env),
} satisfies ExportedHandler<Env>;
