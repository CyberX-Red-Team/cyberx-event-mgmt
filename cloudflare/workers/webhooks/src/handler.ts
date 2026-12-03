/**
 * Webhook intake: verify, enqueue, return 200 fast.
 *
 *   POST /api/webhooks/sendgrid  — ECDSA P-256 signature (WebCrypto), 10-min replay window
 *   POST /api/webhooks/keycloak  — HMAC-SHA256 (hex or base64, optional "sha256=" prefix)
 *   GET  /api/webhooks/health
 *
 * Fails closed: with no verification key/secret configured the endpoint
 * returns 503 (SendGrid/Keycloak retry) unless ALLOW_UNSIGNED_WEBHOOKS="true"
 * (local dev only). The Python handler accepted unsigned requests in that case.
 *
 * 200 is returned only after the queue accepted every message. A failed
 * enqueue returns 500 so the sender retries; the consumer's
 * ON CONFLICT (sendgrid_event_id) DO NOTHING makes partial re-delivery safe.
 */
import {
  chunkEvents,
  isFreshTimestamp,
  log,
  verifyKeycloakSignature,
  verifySendgridSignature,
  type WebhookMessage,
} from "../../../packages/shared/src";

export interface Env {
  WEBHOOK_EVENTS: Queue<WebhookMessage>;
  SENDGRID_WEBHOOK_VERIFICATION_KEY?: string;
  KEYCLOAK_WEBHOOK_SECRET?: string;
  ALLOW_UNSIGNED_WEBHOOKS?: string;
  /**
   * Keep only SendGrid events whose custom arg "env" equals this (the portal tags
   * every message). Staging and production share one SendGrid account, so every
   * event webhook receives every event; unset = keep all.
   */
  SENDGRID_ACCEPT_ENV?: string;
}

/** SendGrid batches are typically < 1 MB; refuse anything absurd. */
export const MAX_SENDGRID_BODY = 5 * 1024 * 1024;
/** Keycloak bodies go into a single queue message (128 KB limit). */
export const MAX_KEYCLOAK_BODY = 100 * 1024;

const json = (status: number, body: unknown): Response =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

async function readBody(request: Request, max: number): Promise<Uint8Array | null> {
  const declared = Number(request.headers.get("Content-Length") ?? "0");
  if (declared > max) return null;
  const bytes = new Uint8Array(await request.arrayBuffer());
  return bytes.length > max ? null : bytes;
}

async function sendgrid(request: Request, env: Env, now: number): Promise<Response> {
  const body = await readBody(request, MAX_SENDGRID_BODY);
  if (!body) return json(413, { detail: "Payload too large" });

  const key = env.SENDGRID_WEBHOOK_VERIFICATION_KEY;
  if (key) {
    const sig = request.headers.get("X-Twilio-Email-Event-Webhook-Signature") ?? "";
    const ts = request.headers.get("X-Twilio-Email-Event-Webhook-Timestamp") ?? "";
    if (!(await verifySendgridSignature(key, sig, ts, body))) {
      log("warn", "sendgrid signature rejected", { hasSig: !!sig, hasTs: !!ts });
      return json(401, { detail: "Invalid webhook signature" });
    }
    if (!isFreshTimestamp(ts, Math.floor(now / 1000))) return json(400, { detail: "Webhook timestamp is too old or invalid" });
  } else if (env.ALLOW_UNSIGNED_WEBHOOKS !== "true") {
    log("error", "SENDGRID_WEBHOOK_VERIFICATION_KEY not set; refusing unsigned webhook");
    return json(503, { detail: "Webhook verification not configured" });
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(new TextDecoder().decode(body));
  } catch {
    return json(400, { detail: "Invalid JSON body" });
  }
  const all = Array.isArray(parsed) ? parsed : [parsed];
  const accept = env.SENDGRID_ACCEPT_ENV;
  const events = accept
    ? all.filter((e) => !!e && typeof e === "object" && (e as Record<string, unknown>).env === accept)
    : all;
  const dropped = all.length - events.length;
  if (dropped) log("info", "sendgrid events for another environment dropped", { dropped, accept });
  if (events.length === 0) return json(200, { status: "ignored", total: all.length, dropped });
  const chunks = chunkEvents(events);
  try {
    for (const chunk of chunks) {
      await env.WEBHOOK_EVENTS.send({ kind: "sendgrid", receivedAt: now, events: chunk });
    }
  } catch (err) {
    log("error", "sendgrid enqueue failed", { error: String(err), events: events.length });
    return json(500, { detail: "Could not queue events; please retry" });
  }
  log("info", "sendgrid batch queued", { events: events.length, messages: chunks.length, dropped });
  return json(200, { status: "queued", total: all.length, queued: events.length, dropped, messages: chunks.length });
}

async function keycloak(request: Request, env: Env, now: number): Promise<Response> {
  const body = await readBody(request, MAX_KEYCLOAK_BODY);
  if (!body) return json(413, { detail: "Payload too large" });

  const secret = env.KEYCLOAK_WEBHOOK_SECRET;
  if (secret) {
    const sig = request.headers.get("X-Keycloak-Signature") ?? "";
    if (!(await verifyKeycloakSignature(secret, sig, body))) {
      // Never log signature values (fixed in the Python handler too).
      log("warn", "keycloak signature rejected", { hasSig: !!sig });
      return json(401, { detail: "Invalid webhook signature" });
    }
  } else if (env.ALLOW_UNSIGNED_WEBHOOKS !== "true") {
    log("error", "KEYCLOAK_WEBHOOK_SECRET not set; refusing unsigned webhook");
    return json(503, { detail: "Webhook verification not configured" });
  }

  const text = new TextDecoder().decode(body);
  try {
    const parsed: unknown = JSON.parse(text);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("not an object");
  } catch {
    return json(400, { detail: "Invalid JSON body" });
  }
  try {
    await env.WEBHOOK_EVENTS.send({ kind: "keycloak", receivedAt: now, body: text });
  } catch (err) {
    log("error", "keycloak enqueue failed", { error: String(err) });
    return json(500, { detail: "Could not queue event; please retry" });
  }
  return json(200, { status: "queued" });
}

export async function handle(request: Request, env: Env, now = Date.now()): Promise<Response> {
  const { pathname } = new URL(request.url);
  const path = pathname.replace(/\/+$/, "");
  if (path === "/api/webhooks/health" && request.method === "GET") {
    return json(200, { status: "healthy", webhooks: ["sendgrid", "keycloak"], via: "cloudflare" });
  }
  if (request.method !== "POST") return json(405, { detail: "Method not allowed" });
  if (path === "/api/webhooks/sendgrid") return sendgrid(request, env, now);
  if (path === "/api/webhooks/keycloak") return keycloak(request, env, now);
  return json(404, { detail: "Not Found" });
}
