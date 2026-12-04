import { describe, expect, it } from "vitest";
import ingestVectors from "../test-vectors/sendgrid_ingest.json";
import normalizeVectors from "../test-vectors/normalize_email.json";
import { chunkEvents } from "./messages";
import { ingestSendgridEvents, normalizeEmail, type EventRow, type IngestStore, type UserState } from "./sendgrid";

interface MemUser { id: number; email: string; status: string | null; ts: number | null }

/** In-memory store with real transaction semantics (copy-on-begin, commit on success). */
export class MemoryStore implements IngestStore {
  users: MemUser[] = [];
  events: Array<EventRow & { id: number }> = [];
  failOnUpdate = false;

  async transaction<T>(fn: Parameters<IngestStore["transaction"]>[0]): Promise<T> {
    const users = structuredClone(this.users);
    const events = structuredClone(this.events);
    const result = await fn({
      lockUsers: async (normalized) => {
        const map = new Map<string, UserState>();
        for (const u of users) {
          const n = normalizeEmail(u.email);
          if (normalized.includes(n)) map.set(n, { userId: u.id, status: u.status, statusTs: u.ts ?? 0 });
        }
        return map;
      },
      insertEvents: async (rows) => {
        const ids: string[] = [];
        let count = 0;
        for (const r of rows) {
          if (r.sgEventId !== null && events.some((e) => e.sgEventId === r.sgEventId)) continue;
          events.push({ ...r, id: events.length + 1 });
          count++;
          if (r.sgEventId !== null) ids.push(r.sgEventId);
        }
        return { count, ids };
      },
      updateUserStatus: async (userId, status, ts) => {
        if (this.failOnUpdate) throw new Error("simulated failure");
        const u = users.find((x) => x.id === userId)!;
        u.status = status;
        u.ts = ts;
      },
    });
    this.users = users;
    this.events = events;
    return result as T;
  }
}

describe("normalizeEmail (shared vectors)", () => {
  for (const [raw, expected] of normalizeVectors.cases as [string, string][]) {
    it(JSON.stringify(raw), () => expect(normalizeEmail(raw)).toBe(expected));
  }
});

describe("ingest scenarios (shared with pytest)", () => {
  for (const s of ingestVectors.scenarios) {
    it(s.name, async () => {
      const store = new MemoryStore();
      store.users = s.users.map((u, i) => ({ id: i + 1, email: u.email, status: u.status, ts: u.status_ts }));
      store.events = s.existing_event_ids.map((id, i) => ({
        id: i + 1, userId: null, emailTo: "seed@example.com", eventType: "seed", sgEventId: id, sgMessageId: null, templateName: null, payloadJson: "{}",
      }));
      const before = store.events.length;

      const result = await ingestSendgridEvents(store, s.events as unknown[], s.now_ts);

      expect([result.inserted, result.duplicates, result.skipped, result.ignored]).toEqual([
        s.expect.inserted, s.expect.duplicates, s.expect.skipped, (s.expect as { ignored?: number }).ignored ?? 0,
      ]);
      expect(store.events.length - before).toBe(s.expect.inserted);
      for (const [email, state] of Object.entries(s.expect.users)) {
        const u = store.users.find((x) => x.email === email)!;
        expect(u.status).toBe(state.status);
        expect(u.ts ?? 0).toBe(state.status_ts);
      }
    });
  }

  it("is all-or-nothing when a later step fails", async () => {
    const store = new MemoryStore();
    store.users = [{ id: 1, email: "a@example.com", status: "GOOD", ts: 0 }];
    store.failOnUpdate = true;
    await expect(
      ingestSendgridEvents(store, [{ email: "a@example.com", event: "bounce", sg_event_id: "z1", timestamp: 5 }]),
    ).rejects.toThrow("simulated failure");
    expect(store.events).toHaveLength(0);
    expect(store.users[0]!.status).toBe("GOOD");
  });

  it("links events to users and keeps the raw payload", async () => {
    const store = new MemoryStore();
    store.users = [{ id: 7, email: "p@example.com", status: "GOOD", ts: 0 }];
    await ingestSendgridEvents(store, [{ email: "P@example.com", event: "deferred", sg_event_id: "p1", extra: 1 }]);
    expect(store.events[0]!.userId).toBe(7);
    expect(JSON.parse(store.events[0]!.payloadJson)).toMatchObject({ event: "deferred", extra: 1 });
  });

  it("stores the portal's template custom arg as templateName", async () => {
    const store = new MemoryStore();
    await ingestSendgridEvents(store, [
      { email: "a@example.com", event: "delivered", sg_event_id: "t1", template: "password_reset", env: "staging" },
      { email: "a@example.com", event: "delivered", sg_event_id: "t2" },
    ]);
    expect(store.events.map((e) => e.templateName)).toEqual(["password_reset", null]);
  });
});

describe("chunkEvents", () => {
  it("splits by encoded size and keeps order", () => {
    const events = Array.from({ length: 50 }, (_, i) => ({ i, pad: "x".repeat(1000) }));
    const chunks = chunkEvents(events, 10_000);
    expect(chunks.length).toBeGreaterThan(1);
    expect(chunks.flat()).toEqual(events);
    for (const c of chunks) expect(new TextEncoder().encode(JSON.stringify(c)).length).toBeLessThanOrEqual(10_000);
  });

  it("returns one chunk for small batches and none for empty", () => {
    expect(chunkEvents([{ a: 1 }])).toHaveLength(1);
    expect(chunkEvents([])).toHaveLength(0);
  });
});
