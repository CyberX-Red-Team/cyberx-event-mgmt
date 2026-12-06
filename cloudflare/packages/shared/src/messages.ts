/** Messages on the webhook-events queue (producer: webhooks Worker, consumer: queue-consumer). */

export interface SendgridMessage {
  kind: "sendgrid";
  /** Unix ms when the webhooks Worker accepted the delivery. */
  receivedAt: number;
  /** Verbatim SendGrid event objects (one delivery may be split across messages). */
  events: unknown[];
}

export interface KeycloakMessage {
  kind: "keycloak";
  receivedAt: number;
  /** Raw request body (already signature-checked). */
  body: string;
}

/** Amazon SES events (via SNS), already converted to SendGrid-shaped events. */
export interface SesMessage {
  kind: "ses";
  receivedAt: number;
  events: unknown[];
}

export type WebhookMessage = SendgridMessage | KeycloakMessage | SesMessage;

/**
 * Queue messages are limited to 128 KB (1 KB = 1000 bytes, ~100 bytes of
 * metadata; Queues limits page, checked 2026-11-28). Split a
 * SendGrid batch into groups whose JSON stays under `maxBytes`. An event
 * larger than maxBytes on its own still gets a message of its own and will
 * be rejected by the queue; SendGrid events are ~1 KB, so this doesn't happen
 * in practice.
 */
export function chunkEvents(events: unknown[], maxBytes = 100_000): unknown[][] {
  const enc = new TextEncoder();
  const chunks: unknown[][] = [];
  let current: unknown[] = [];
  let size = 2; // "[]"
  for (const e of events) {
    const n = enc.encode(JSON.stringify(e)).length + 1;
    if (current.length > 0 && size + n > maxBytes) {
      chunks.push(current);
      current = [];
      size = 2;
    }
    current.push(e);
    size += n;
  }
  if (current.length > 0) chunks.push(current);
  return chunks;
}
