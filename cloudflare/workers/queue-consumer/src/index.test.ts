import postgres from "postgres";
import { afterAll, beforeEach, describe, expect, it } from "vitest";
import ingestVectors from "../../../packages/shared/test-vectors/sendgrid_ingest.json";
import { ingestSendgridEvents, type WebhookMessage } from "../../../packages/shared/src";
import { backoffSeconds, handleBatch, type DeadLetter, type Env } from "./handler";
import { pgStore } from "./pgStore";

class FakeMessage {
  acked = false;
  retried?: { delaySeconds?: number };
  constructor(public body: WebhookMessage, public attempts = 1, public id = Math.random().toString(36).slice(2)) {}
  ack() { this.acked = true; }
  retry(opts?: { delaySeconds?: number }) { this.retried = opts ?? {}; }
}

const ctx = { waitUntil: () => {}, passThroughOnException: () => {} } as unknown as ExecutionContext;
const batchOf = (...messages: FakeMessage[]) => ({ queue: "q", messages, ackAll() {}, retryAll() {} }) as unknown as MessageBatch<WebhookMessage>;

function portal(status: number, calls: Array<{ path: string; auth: string | null; body: string }>): Fetcher {
  return {
    fetch: async (req: Request) => {
      const url = new URL(req.url);
      calls.push({ path: url.pathname, auth: req.headers.get("X-Internal-Auth"), body: await req.text() });
      return new Response("{}", { status });
    },
  } as unknown as Fetcher;
}

class FakeDLQ {
  sent: DeadLetter[] = [];
  async send(m: DeadLetter) { this.sent.push(m); }
}

describe("queue consumer: forwarding + retry policy", () => {
  it("forwards keycloak events to the portal with the internal secret and acks", async () => {
    const calls: Array<{ path: string; auth: string | null; body: string }> = [];
    const env: Env = { PORTAL: portal(200, calls), INTERNAL_API_SECRET: "s3cret" };
    const m = new FakeMessage({ kind: "keycloak", receivedAt: 1, body: '{"type":"access.LOGIN"}' });
    await handleBatch(batchOf(m), env, ctx);
    expect(m.acked).toBe(true);
    expect(calls).toEqual([{ path: "/api/internal/webhooks/keycloak", auth: "s3cret", body: '{"type":"access.LOGIN"}' }]);
  });

  it("retries with backoff on portal 5xx", async () => {
    const env: Env = { PORTAL: portal(503, []), INTERNAL_API_SECRET: "s" };
    const m = new FakeMessage({ kind: "keycloak", receivedAt: 1, body: "{}" }, 3);
    await handleBatch(batchOf(m), env, ctx);
    expect(m.acked).toBe(false);
    expect(m.retried).toEqual({ delaySeconds: 120 });
  });

  it("dead-letters permanent 4xx failures instead of retrying", async () => {
    const dlq = new FakeDLQ();
    const env = { PORTAL: portal(400, []), INTERNAL_API_SECRET: "s", DEAD_LETTERS: dlq } as unknown as Env;
    const m = new FakeMessage({ kind: "keycloak", receivedAt: 1, body: "[]" });
    await handleBatch(batchOf(m), env, ctx);
    expect(m.acked).toBe(true);
    expect(dlq.sent).toHaveLength(1);
    expect(dlq.sent[0]!.reason).toContain("400");
  });

  it("treats 429 as transient", async () => {
    const env: Env = { PORTAL: portal(429, []), INTERNAL_API_SECRET: "s" };
    const m = new FakeMessage({ kind: "keycloak", receivedAt: 1, body: "{}" });
    await handleBatch(batchOf(m), env, ctx);
    expect(m.retried).toBeDefined();
  });

  it("SENDGRID_SINK=portal forwards the event array", async () => {
    const calls: Array<{ path: string; auth: string | null; body: string }> = [];
    const env: Env = { PORTAL: portal(200, calls), INTERNAL_API_SECRET: "s", SENDGRID_SINK: "portal" };
    const events = [{ email: "a@b.c", event: "open" }];
    const m = new FakeMessage({ kind: "sendgrid", receivedAt: 1, events });
    await handleBatch(batchOf(m), env, ctx);
    expect(m.acked).toBe(true);
    expect(calls[0]!.path).toBe("/api/internal/webhooks/sendgrid");
    expect(JSON.parse(calls[0]!.body)).toEqual(events);
  });

  it("ses messages take the same ingest path as sendgrid", async () => {
    const calls: Array<{ path: string; auth: string | null; body: string }> = [];
    const env: Env = { PORTAL: portal(200, calls), INTERNAL_API_SECRET: "s", SENDGRID_SINK: "portal" };
    const events = [{ email: "a@b.c", event: "delivered", sg_event_id: "ses:m1", provider: "ses" }];
    const m = new FakeMessage({ kind: "ses", receivedAt: 1, events });
    await handleBatch(batchOf(m), env, ctx);
    expect(m.acked).toBe(true);
    expect(calls[0]!.path).toBe("/api/internal/webhooks/sendgrid");
    expect(JSON.parse(calls[0]!.body)).toEqual(events);

    const noDb = new FakeMessage({ kind: "ses", receivedAt: 1, events });
    await handleBatch(batchOf(noDb), { INTERNAL_API_SECRET: "s" }, ctx);
    expect(noDb.retried).toBeDefined();
  });

  it("retries sendgrid messages when Hyperdrive is missing", async () => {
    const m = new FakeMessage({ kind: "sendgrid", receivedAt: 1, events: [] });
    await handleBatch(batchOf(m), { INTERNAL_API_SECRET: "s" }, ctx);
    expect(m.retried).toBeDefined();
  });

  it("one failing message does not block the others", async () => {
    let n = 0;
    const flaky = { fetch: async () => new Response("{}", { status: n++ === 0 ? 500 : 200 }) } as unknown as Fetcher;
    const env: Env = { PORTAL: flaky, INTERNAL_API_SECRET: "s" };
    const a = new FakeMessage({ kind: "keycloak", receivedAt: 1, body: "{}" });
    const b = new FakeMessage({ kind: "keycloak", receivedAt: 1, body: "{}" });
    await handleBatch(batchOf(a, b), env, ctx);
    expect(a.retried).toBeDefined();
    expect(b.acked).toBe(true);
  });

  it("backoff doubles and caps at an hour", () => {
    expect([1, 2, 3, 4].map(backoffSeconds)).toEqual([30, 60, 120, 240]);
    expect(backoffSeconds(20)).toBe(3600);
  });
});

/**
 * Real PostgreSQL: runs the shared ingest scenarios through pgStore. Needs a
 * database migrated to Alembic head (CI: the cloudflare job; locally:
 * TEST_PG_URL=postgres://... npm test). Skipped when TEST_PG_URL is unset.
 * WARNING: truncates users and email_events in that database.
 */
const PG_URL = process.env.TEST_PG_URL;
describe.skipIf(!PG_URL)("pgStore against PostgreSQL", () => {
  const sql = postgres(PG_URL ?? "postgres://unused", { max: 2, onnotice: () => {} });
  afterAll(() => sql.end());
  beforeEach(async () => {
    await sql`TRUNCATE email_events, users RESTART IDENTITY CASCADE`;
  });

  async function seedUser(email: string, status: string | null, ts: number | null) {
    const normalized = (await import("../../../packages/shared/src")).normalizeEmail(email);
    await sql`
      INSERT INTO users (email, email_normalized, first_name, last_name, country, confirmed, email_status, email_status_timestamp, role)
      VALUES (${email}, ${normalized}, 'T', 'U', 'USA', 'UNKNOWN', ${status ?? "GOOD"}, ${ts}, 'invitee')`;
  }

  for (const s of ingestVectors.scenarios) {
    it(s.name, async () => {
      for (const u of s.users) await seedUser(u.email, u.status, u.status_ts);
      for (const id of s.existing_event_ids) {
        await sql`INSERT INTO email_events (email_to, event_type, sendgrid_event_id) VALUES ('seed@example.com', 'seed', ${id})`;
      }
      const before = (await sql<{ n: number }[]>`SELECT count(*)::int AS n FROM email_events`)[0]!.n;

      const result = await ingestSendgridEvents(pgStore(sql), s.events as unknown[], s.now_ts);

      expect([result.inserted, result.duplicates, result.skipped]).toEqual([s.expect.inserted, s.expect.duplicates, s.expect.skipped]);
      const after = (await sql<{ n: number }[]>`SELECT count(*)::int AS n FROM email_events`)[0]!.n;
      expect(after - before).toBe(s.expect.inserted);
      for (const [email, state] of Object.entries(s.expect.users)) {
        const [u] = await sql<{ email_status: string; ts: string }[]>`
          SELECT email_status, COALESCE(email_status_timestamp, 0)::text AS ts FROM users WHERE email = ${email}`;
        expect(u!.email_status).toBe(state.status);
        expect(Number(u!.ts)).toBe(state.status_ts);
      }
    });
  }

  it("stores payload as JSON, links user, sets processed=false", async () => {
    await seedUser("j@example.com", "GOOD", 0);
    await ingestSendgridEvents(pgStore(sql), [{ email: "j@example.com", event: "deferred", sg_event_id: "j1", n: 1 }]);
    const [row] = await sql<{ user_id: number; processed: boolean; ev: string }[]>`
      SELECT user_id, processed, payload->>'event' AS ev FROM email_events WHERE sendgrid_event_id = 'j1'`;
    expect(row).toEqual({ user_id: 1, processed: false, ev: "deferred" });
  });

  it("stores the template custom arg in template_name", async () => {
    await ingestSendgridEvents(pgStore(sql), [
      { email: "t@example.com", event: "delivered", sg_event_id: "tn1", template: "password_reset" },
      { email: "t@example.com", event: "delivered", sg_event_id: "tn2" },
    ]);
    const rows = await sql<{ sendgrid_event_id: string; template_name: string | null }[]>`
      SELECT sendgrid_event_id, template_name FROM email_events
      WHERE sendgrid_event_id IN ('tn1', 'tn2') ORDER BY sendgrid_event_id`;
    expect(rows).toEqual([
      { sendgrid_event_id: "tn1", template_name: "password_reset" },
      { sendgrid_event_id: "tn2", template_name: null },
    ]);
  });

  it("rolls the whole message back on failure", async () => {
    await seedUser("r@example.com", "GOOD", 0);
    const store = pgStore(sql);
    const failing = {
      transaction: <T>(fn: Parameters<typeof store.transaction>[0]) =>
        store.transaction(async (tx) => {
          await fn({ ...tx, updateUserStatus: async () => { throw new Error("boom"); } });
          return undefined as T;
        }),
    };
    await expect(ingestSendgridEvents(failing, [{ email: "r@example.com", event: "bounce", sg_event_id: "r1", timestamp: 9 }])).rejects.toThrow("boom");
    const rows = await sql<{ n: number }[]>`SELECT count(*)::int AS n FROM email_events WHERE sendgrid_event_id = 'r1'`;
    expect(rows[0]!.n).toBe(0);
  });
});
