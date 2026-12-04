/**
 * PostgreSQL implementation of IngestStore (postgres.js; via Hyperdrive in
 * production, a direct URL in tests). One SendGrid message = one transaction.
 */
import type postgres from "postgres";
import type { EventRow, IngestStore, IngestTx, UserState } from "../../../packages/shared/src";

type Sql = postgres.Sql | postgres.TransactionSql;

function txOps(sql: Sql): IngestTx {
  return {
    async lockUsers(normalized) {
      // FOR UPDATE: a concurrent batch for the same user waits, so status
      // updates apply in a consistent order (same as the Python path).
      const rows = await sql<{ id: number; email_normalized: string; email_status: string | null; ts: string }[]>`
        SELECT id, email_normalized, email_status, COALESCE(email_status_timestamp, 0)::text AS ts
        FROM users
        WHERE email_normalized = ANY(${normalized}::text[])
        ORDER BY id
        FOR UPDATE`;
      const users = new Map<string, UserState>();
      for (const r of rows) users.set(r.email_normalized, { userId: r.id, status: r.email_status, statusTs: Number(r.ts) });
      return users;
    },

    async insertEvents(rows: EventRow[]) {
      // unnest keeps arrival order and lets us cast the payload text to json.
      // processed is set explicitly: the column's default lives in SQLAlchemy,
      // not in the database.
      const inserted = await sql<{ sendgrid_event_id: string | null }[]>`
        INSERT INTO email_events
          (user_id, email_to, event_type, sendgrid_event_id, sendgrid_message_id, template_name, payload, processed)
        SELECT u, e, t, s, m, n, p::json, false
        FROM unnest(
          ${rows.map((r) => r.userId)}::int[],
          ${rows.map((r) => r.emailTo)}::text[],
          ${rows.map((r) => r.eventType)}::text[],
          ${rows.map((r) => r.sgEventId)}::text[],
          ${rows.map((r) => r.sgMessageId)}::text[],
          ${rows.map((r) => r.templateName)}::text[],
          ${rows.map((r) => r.payloadJson)}::text[]
        ) AS x(u, e, t, s, m, n, p)
        ON CONFLICT (sendgrid_event_id) DO NOTHING
        RETURNING sendgrid_event_id`;
      return {
        count: inserted.length,
        ids: inserted.map((r) => r.sendgrid_event_id).filter((id): id is string => id !== null),
      };
    },

    async updateUserStatus(userId, status, statusTs) {
      await sql`
        UPDATE users SET email_status = ${status}, email_status_timestamp = ${statusTs}
        WHERE id = ${userId}`;
    },
  };
}

export function pgStore(sql: postgres.Sql): IngestStore {
  return {
    transaction: <T>(fn: (tx: IngestTx) => Promise<T>) =>
      sql.begin((tx) => fn(txOps(tx))) as Promise<T>,
  };
}
