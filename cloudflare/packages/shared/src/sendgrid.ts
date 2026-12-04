/**
 * SendGrid batch ingest — TypeScript twin of backend/app/services/email_event_ingest.py.
 *
 * Both implementations are tested against ../test-vectors/sendgrid_ingest.json
 * and normalize_email.json. Change them together.
 */

/**
 * Engagement events are never stored: the Privacy Policy says we don't track
 * whether people open our emails or click links. Counted as "ignored", dropped.
 */
export const IGNORED_EVENT_TYPES: ReadonlySet<string> = new Set(["open", "click"]);

export const EMAIL_STATUS_MAP: Readonly<Record<string, string>> = {
  bounce: "BOUNCED",
  dropped: "BOUNCED",
  spamreport: "SPAM_REPORTED",
  unsubscribe: "UNSUBSCRIBED",
  group_unsubscribe: "UNSUBSCRIBED",
  delivered: "GOOD",
  group_resubscribe: "GOOD",
};

const GMAIL_DOMAINS = new Set(["gmail.com", "googlemail.com"]);

/** Mirror of app.api.utils.validation.normalize_email. */
export function normalizeEmail(email: string): string {
  if (!email) return email;
  // Python str.strip() + lower(); trim() covers the same ASCII whitespace.
  const e = email.trim().toLowerCase();
  const at = e.lastIndexOf("@");
  if (at === -1) return e;
  let local = e.slice(0, at);
  const domain = e.slice(at + 1);
  if (GMAIL_DOMAINS.has(domain) || domain.endsWith(".google.com")) local = local.replace(/\./g, "");
  return `${local}@${domain}`;
}

export interface ParsedEvent {
  email: string;
  emailNormalized: string;
  eventType: string;
  sgEventId: string | null;
  sgMessageId: string | null;
  timestamp: number | null;
  payload: Record<string, unknown>;
  /** The portal's "template" custom arg (email_events.template_name). */
  templateName: string | null;
}

export interface UserState {
  userId: number;
  status: string | null;
  statusTs: number; // 0 when never set
}

export interface IngestResult {
  received: number;
  skipped: number;
  ignored: number;
  inserted: number;
  duplicates: number;
  statusChanges: Array<{ userId: number; from: string | null; to: string }>;
}

function asInt(v: unknown): number | null {
  if (v === null || v === undefined || typeof v === "boolean") return null;
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? Math.trunc(n) : null;
}

const str = (v: unknown, max: number): string | null =>
  v === null || v === undefined || v === "" || v === 0 || v === false ? null : String(v).slice(0, max);

export function parseEvents(raw: unknown[]): { events: ParsedEvent[]; skipped: number; ignored: number } {
  const events: ParsedEvent[] = [];
  let skipped = 0;
  let ignored = 0;
  for (const item of raw) {
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      skipped++;
      continue;
    }
    const r = item as Record<string, unknown>;
    if (typeof r.email !== "string" || !r.email || typeof r.event !== "string" || !r.event) {
      skipped++;
      continue;
    }
    if (IGNORED_EVENT_TYPES.has(r.event)) {
      ignored++;
      continue;
    }
    events.push({
      email: r.email.slice(0, 255),
      emailNormalized: normalizeEmail(r.email),
      eventType: r.event.slice(0, 50),
      sgEventId: str(r.sg_event_id, 255),
      sgMessageId: str(r.sg_message_id, 255),
      timestamp: asInt(r.timestamp),
      payload: r,
      templateName: str(r.template, 100),
    });
  }
  return { events, skipped, ignored };
}

/** True for each event inserted by this batch; first occurrence of an id only. */
export function markNew(events: ParsedEvent[], insertedIds: Set<string>): boolean[] {
  const seen = new Set<string>();
  return events.map((e) => {
    if (e.sgEventId === null) return true;
    if (insertedIds.has(e.sgEventId) && !seen.has(e.sgEventId)) {
      seen.add(e.sgEventId);
      return true;
    }
    return false;
  });
}

/** Replay new events in arrival order; `event_ts >= current_ts` wins (as in Python). */
export function planStatusUpdates(
  events: ParsedEvent[],
  isNew: boolean[],
  users: Map<string, UserState>,
  nowTs: number,
): Map<number, UserState> {
  const touched = new Map<number, UserState>();
  events.forEach((e, i) => {
    if (!isNew[i]) return;
    const state = users.get(e.emailNormalized);
    const next = EMAIL_STATUS_MAP[e.eventType];
    if (!state || !next) return;
    const ts = e.timestamp || nowTs;
    if (ts >= state.statusTs) {
      state.status = next;
      state.statusTs = ts;
      touched.set(state.userId, state);
    }
  });
  return touched;
}

export interface EventRow {
  userId: number | null;
  emailTo: string;
  eventType: string;
  sgEventId: string | null;
  sgMessageId: string | null;
  templateName: string | null;
  payloadJson: string;
}

/** Operations ingest needs inside ONE database transaction. */
export interface IngestTx {
  /** Lock and return the users with these normalized emails, keyed by email_normalized. */
  lockUsers(normalized: string[]): Promise<Map<string, UserState>>;
  /** INSERT ... ON CONFLICT (sendgrid_event_id) DO NOTHING; return count + inserted ids. */
  insertEvents(rows: EventRow[]): Promise<{ count: number; ids: string[] }>;
  updateUserStatus(userId: number, status: string, statusTs: number): Promise<void>;
}

export interface IngestStore {
  transaction<T>(fn: (tx: IngestTx) => Promise<T>): Promise<T>;
}

export const INSERT_CHUNK = 1000;

export async function ingestSendgridEvents(
  store: IngestStore,
  raw: unknown[],
  nowTs: number = Math.floor(Date.now() / 1000),
): Promise<IngestResult> {
  const { events, skipped, ignored } = parseEvents(raw);
  const result: IngestResult = { received: raw.length, skipped, ignored, inserted: 0, duplicates: 0, statusChanges: [] };
  if (events.length === 0) return result;

  await store.transaction(async (tx) => {
    const normalized = [...new Set(events.map((e) => e.emailNormalized))].sort();
    const users = await tx.lockUsers(normalized);
    const before = new Map([...users.values()].map((u) => [u.userId, u.status]));

    const insertedIds = new Set<string>();
    let inserted = 0;
    for (let start = 0; start < events.length; start += INSERT_CHUNK) {
      const chunk = events.slice(start, start + INSERT_CHUNK);
      const res = await tx.insertEvents(
        chunk.map((e) => ({
          userId: users.get(e.emailNormalized)?.userId ?? null,
          emailTo: e.email,
          eventType: e.eventType,
          sgEventId: e.sgEventId,
          sgMessageId: e.sgMessageId,
          templateName: e.templateName,
          payloadJson: JSON.stringify(e.payload),
        })),
      );
      inserted += res.count;
      res.ids.forEach((id) => insertedIds.add(id));
    }

    const changes: IngestResult["statusChanges"] = [];
    for (const state of planStatusUpdates(events, markNew(events, insertedIds), users, nowTs).values()) {
      await tx.updateUserStatus(state.userId, state.status!, state.statusTs);
      const from = before.get(state.userId) ?? null;
      if (from !== state.status) changes.push({ userId: state.userId, from, to: state.status! });
    }
    // Only publish results once the transaction body has fully succeeded.
    result.inserted = inserted;
    result.duplicates = events.length - inserted;
    result.statusChanges = changes;
  });
  return result;
}
