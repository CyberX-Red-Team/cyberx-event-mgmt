import { describe, expect, it } from "vitest";
import vectors from "../../../packages/shared/test-vectors/webhook_signatures.json";
import type { WebhookMessage } from "../../../packages/shared/src";
import { handle, MAX_KEYCLOAK_BODY, type Env } from "./handler";

class FakeQueue {
  sent: WebhookMessage[] = [];
  fail = false;
  async send(m: WebhookMessage) {
    if (this.fail) throw new Error("queue unavailable");
    this.sent.push(m);
  }
}

const sg = vectors.sendgrid;
const kc = vectors.keycloak;
const goodSg = sg.cases[0]!;
const NOW = Number(goodSg.timestamp) * 1000 + 5_000;

function env(overrides: Partial<Env> = {}): Env & { WEBHOOK_EVENTS: FakeQueue } {
  return {
    WEBHOOK_EVENTS: new FakeQueue(),
    SENDGRID_WEBHOOK_VERIFICATION_KEY: sg.public_key,
    KEYCLOAK_WEBHOOK_SECRET: kc.secret,
    ...overrides,
  } as Env & { WEBHOOK_EVENTS: FakeQueue };
}

const sgReq = (body: string, sig = goodSg.signature, ts = goodSg.timestamp) =>
  new Request("https://webhooks.example/api/webhooks/sendgrid", {
    method: "POST",
    body,
    headers: {
      "Content-Type": "application/json",
      "X-Twilio-Email-Event-Webhook-Signature": sig,
      "X-Twilio-Email-Event-Webhook-Timestamp": ts,
    },
  });

const kcReq = (body: string, sig: string) =>
  new Request("https://webhooks.example/api/webhooks/keycloak", {
    method: "POST",
    body,
    headers: { "Content-Type": "application/json", "X-Keycloak-Signature": sig },
  });

describe("SendGrid environment filter (shared SendGrid account)", () => {
  const unsigned = (accept?: string) =>
    env({ SENDGRID_WEBHOOK_VERIFICATION_KEY: undefined, ALLOW_UNSIGNED_WEBHOOKS: "true", SENDGRID_ACCEPT_ENV: accept });
  const batch = JSON.stringify([
    { email: "a@x.org", event: "delivered", sg_event_id: "s1", env: "staging" },
    { email: "b@x.org", event: "bounce", sg_event_id: "p1", env: "production" },
    { email: "c@x.org", event: "delivered", sg_event_id: "u1" },
  ]);

  it("keeps only events tagged for this environment (untagged dropped)", async () => {
    const e = unsigned("staging");
    const resp = await handle(sgReq(batch, "", ""), e, NOW);
    expect(resp.status).toBe(200);
    expect(await resp.json()).toMatchObject({ status: "queued", total: 3, queued: 1, dropped: 2 });
    expect(e.WEBHOOK_EVENTS.sent.flatMap((m) => (m as { events: { sg_event_id: string }[] }).events.map((x) => x.sg_event_id))).toEqual(["s1"]);
  });

  it("acknowledges a batch with nothing for this environment without queueing", async () => {
    const e = unsigned("staging");
    const resp = await handle(sgReq(JSON.stringify([{ email: "b@x.org", event: "delivered", env: "production" }]), "", ""), e, NOW);
    expect(resp.status).toBe(200);
    expect(await resp.json()).toMatchObject({ status: "ignored", dropped: 1 });
    expect(e.WEBHOOK_EVENTS.sent).toEqual([]);
  });

  it("keeps everything when no environment is configured", async () => {
    const e = unsigned(undefined);
    await handle(sgReq(batch, "", ""), e, NOW);
    expect(e.WEBHOOK_EVENTS.sent.flatMap((m) => (m as { events: unknown[] }).events)).toHaveLength(3);
  });
});

describe("POST /api/webhooks/sendgrid", () => {
  it("verifies, enqueues verbatim events, returns 200", async () => {
    const e = env();
    const resp = await handle(sgReq(goodSg.body), e, NOW);
    expect(resp.status).toBe(200);
    expect(e.WEBHOOK_EVENTS.sent).toEqual([{ kind: "sendgrid", receivedAt: NOW, events: JSON.parse(goodSg.body) }]);
  });

  it("rejects a bad signature with 401 and enqueues nothing", async () => {
    const e = env();
    const resp = await handle(sgReq(goodSg.body + " "), e, NOW);
    expect(resp.status).toBe(401);
    expect(e.WEBHOOK_EVENTS.sent).toHaveLength(0);
  });

  it("rejects stale timestamps (replay) with 400", async () => {
    const resp = await handle(sgReq(goodSg.body), env(), NOW + 3_600_000);
    expect(resp.status).toBe(400);
  });

  it("fails closed (503) when no verification key is configured", async () => {
    const resp = await handle(sgReq(goodSg.body), env({ SENDGRID_WEBHOOK_VERIFICATION_KEY: "" }), NOW);
    expect(resp.status).toBe(503);
  });

  it("accepts unsigned only with ALLOW_UNSIGNED_WEBHOOKS=true", async () => {
    const e = env({ SENDGRID_WEBHOOK_VERIFICATION_KEY: "", ALLOW_UNSIGNED_WEBHOOKS: "true" });
    const resp = await handle(sgReq('{"email":"a@b.c","event":"open"}', "", ""), e, NOW);
    expect(resp.status).toBe(200);
    expect((e.WEBHOOK_EVENTS.sent[0] as { events: unknown[] }).events).toHaveLength(1);
  });

  it("returns 400 for invalid JSON", async () => {
    const e = env({ SENDGRID_WEBHOOK_VERIFICATION_KEY: "", ALLOW_UNSIGNED_WEBHOOKS: "true" });
    expect((await handle(sgReq("{nope"), e, NOW)).status).toBe(400);
  });

  it("returns 500 when the queue rejects, so SendGrid retries", async () => {
    const e = env();
    e.WEBHOOK_EVENTS.fail = true;
    expect((await handle(sgReq(goodSg.body), e, NOW)).status).toBe(500);
  });

  it("splits large batches across messages", async () => {
    const e = env({ SENDGRID_WEBHOOK_VERIFICATION_KEY: "", ALLOW_UNSIGNED_WEBHOOKS: "true" });
    const events = Array.from({ length: 400 }, (_, i) => ({ email: `u${i}@x.org`, event: "open", sg_event_id: `id${i}`, pad: "y".repeat(500) }));
    const resp = await handle(sgReq(JSON.stringify(events)), e, NOW);
    expect(resp.status).toBe(200);
    expect(e.WEBHOOK_EVENTS.sent.length).toBeGreaterThan(1);
    expect(e.WEBHOOK_EVENTS.sent.flatMap((m) => (m as { events: unknown[] }).events)).toHaveLength(400);
  });
});

describe("POST /api/webhooks/keycloak", () => {
  const good = kc.cases[0]!;

  it("verifies HMAC and enqueues the raw body", async () => {
    const e = env();
    const resp = await handle(kcReq(good.body, good.signature), e, NOW);
    expect(resp.status).toBe(200);
    expect(e.WEBHOOK_EVENTS.sent).toEqual([{ kind: "keycloak", receivedAt: NOW, body: good.body }]);
  });

  it("rejects a bad signature", async () => {
    expect((await handle(kcReq(good.body, "00"), env(), NOW)).status).toBe(401);
  });

  it("fails closed without a secret", async () => {
    expect((await handle(kcReq(good.body, good.signature), env({ KEYCLOAK_WEBHOOK_SECRET: "" }), NOW)).status).toBe(503);
  });

  it("rejects non-object JSON", async () => {
    const e = env({ KEYCLOAK_WEBHOOK_SECRET: "", ALLOW_UNSIGNED_WEBHOOKS: "true" });
    expect((await handle(kcReq("[1,2]", ""), e, NOW)).status).toBe(400);
  });

  it("rejects oversized bodies", async () => {
    const e = env({ KEYCLOAK_WEBHOOK_SECRET: "", ALLOW_UNSIGNED_WEBHOOKS: "true" });
    const big = JSON.stringify({ pad: "z".repeat(MAX_KEYCLOAK_BODY) });
    expect((await handle(kcReq(big, ""), e, NOW)).status).toBe(413);
  });
});

describe("routing", () => {
  it("health and 404/405", async () => {
    expect((await handle(new Request("https://w/api/webhooks/health"), env())).status).toBe(200);
    expect((await handle(new Request("https://w/api/webhooks/other", { method: "POST" }), env())).status).toBe(404);
    expect((await handle(new Request("https://w/api/webhooks/sendgrid"), env())).status).toBe(405);
  });
});
