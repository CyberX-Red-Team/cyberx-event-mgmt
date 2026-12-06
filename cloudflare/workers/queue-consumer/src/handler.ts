/**
 * Consumer for the webhook-events queue.
 *
 * sendgrid, ses → one transaction per message, directly in Postgres via Hyperdrive
 *            (SENDGRID_SINK=hyperdrive, default), or forwarded to the portal's
 *            /api/internal/webhooks/sendgrid (SENDGRID_SINK=portal, e.g. while
 *            Hyperdrive isn't provisioned yet). Works while the portal is down.
 * keycloak → forwarded to the portal's /api/internal/webhooks/keycloak, since
 *            it needs app logic (audit log, PowerDNS account assignment).
 *
 * Failure handling, per message:
 *   transient (DB/network error, portal 5xx/429) → retry with exponential
 *     backoff; after max_retries (wrangler config) the queue moves it to the
 *     dead-letter queue.
 *   permanent (portal 4xx other than 408/429, unknown kind) → sent straight
 *     to the DLQ and acked; retrying cannot help.
 */
import postgres from "postgres";
import { ingestSendgridEvents, log, portalRequest, type PortalEnv, type WebhookMessage } from "../../../packages/shared/src";
import { pgStore } from "./pgStore";

export interface Env extends PortalEnv {
  HYPERDRIVE?: Hyperdrive;
  DEAD_LETTERS?: Queue<DeadLetter>;
  SENDGRID_SINK?: "hyperdrive" | "portal";
}

export interface DeadLetter {
  reason: string;
  failedAt: number;
  message: WebhookMessage;
}

export class PermanentError extends Error {}

/** 30s, 60s, 120s ... capped at 1h. */
export function backoffSeconds(attempts: number): number {
  return Math.min(30 * 2 ** Math.max(0, attempts - 1), 3600);
}

async function forward(env: Env, path: string, body: string): Promise<void> {
  const resp = await portalRequest(env, path, { method: "POST", body });
  if (resp.ok) return;
  const text = (await resp.text()).slice(0, 300);
  if (resp.status >= 400 && resp.status < 500 && resp.status !== 408 && resp.status !== 429) {
    throw new PermanentError(`portal ${path} returned ${resp.status}: ${text}`);
  }
  throw new Error(`portal ${path} returned ${resp.status}: ${text}`);
}

export interface Deps {
  /** Create a postgres.js client; overridden in tests. */
  sql: (env: Env) => postgres.Sql;
}

export const defaultDeps: Deps = {
  // Hyperdrive pools connections at the edge, so a small client per batch is fine.
  sql: (env) => postgres(env.HYPERDRIVE!.connectionString, { max: 5, fetch_types: false, prepare: true }),
};

export async function processMessage(msg: WebhookMessage, env: Env, getSql: () => postgres.Sql): Promise<void> {
  switch (msg.kind) {
    // SES events arrive already converted to the SendGrid event shape
    // (sesEventToIngestEvents), so both go through the same ingest.
    case "sendgrid":
    case "ses": {
      if ((env.SENDGRID_SINK ?? "hyperdrive") === "portal") {
        await forward(env, "/api/internal/webhooks/sendgrid", JSON.stringify(msg.events));
        return;
      }
      if (!env.HYPERDRIVE) throw new Error("HYPERDRIVE binding missing (set SENDGRID_SINK=portal to forward instead)");
      const result = await ingestSendgridEvents(pgStore(getSql()), msg.events);
      log("info", `${msg.kind} ingested`, { ...result, statusChanges: result.statusChanges.length });
      return;
    }
    case "keycloak":
      await forward(env, "/api/internal/webhooks/keycloak", msg.body);
      return;
    default:
      throw new PermanentError(`unknown message kind: ${(msg as { kind?: unknown }).kind}`);
  }
}

export async function handleBatch(
  batch: MessageBatch<WebhookMessage>,
  env: Env,
  ctx: ExecutionContext,
  deps: Deps = defaultDeps,
): Promise<void> {
  let sql: postgres.Sql | undefined;
  const getSql = () => (sql ??= deps.sql(env));
  try {
    // Sequential: keeps per-user status updates in queue order and the
    // Hyperdrive client small.
    for (const message of batch.messages) {
      try {
        await processMessage(message.body, env, getSql);
        message.ack();
      } catch (err) {
        if (err instanceof PermanentError && env.DEAD_LETTERS) {
          log("error", "permanent failure; dead-lettering", { id: message.id, error: String(err) });
          await env.DEAD_LETTERS.send({ reason: String(err), failedAt: Date.now(), message: message.body });
          message.ack();
        } else {
          const delaySeconds = backoffSeconds(message.attempts);
          log("warn", "processing failed; will retry", {
            id: message.id, attempts: message.attempts, delaySeconds, error: String(err),
          });
          message.retry({ delaySeconds });
        }
      }
    }
  } finally {
    if (sql) ctx.waitUntil(sql.end({ timeout: 5 }));
  }
}
