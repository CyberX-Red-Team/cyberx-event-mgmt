/**
 * Amazon SES events delivered by Amazon SNS (HTTPS subscription).
 *
 * 1. verifySnsMessage: SNS signs every message (SignatureVersion 2 =
 *    RSA-SHA256; version 1/SHA1 is refused, so the topic must be set to 2).
 *    The signing certificate is fetched only from https://sns.<region>.amazonaws.com/,
 *    where <region> comes from the topic ARN the caller already allowlisted.
 * 2. sesEventToIngestEvents: one SES event becomes SendGrid-shaped events, so the
 *    existing ingest (email_events + users.email_status) handles both providers.
 *
 * Only what the portal needs is kept: SES events also carry the message's
 * headers and subject, which are not stored.
 */
import { b64decode } from "./crypto";

const enc = new TextEncoder();

export interface SnsEnvelope {
  Type: string;
  MessageId: string;
  TopicArn: string;
  Message: string;
  Timestamp: string;
  SignatureVersion: string;
  Signature: string;
  SigningCertURL: string;
  Subject?: string;
  SubscribeURL?: string;
  Token?: string;
}

const REQUIRED = ["Type", "MessageId", "TopicArn", "Message", "Timestamp", "SignatureVersion", "Signature", "SigningCertURL"] as const;

export function parseSnsEnvelope(text: string): SnsEnvelope | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
  const r = parsed as Record<string, unknown>;
  for (const k of REQUIRED) if (typeof r[k] !== "string") return null;
  return r as unknown as SnsEnvelope;
}

/** arn:aws:sns:<region>:<account>:<topic> → region, or null. */
export function topicRegion(topicArn: string): string | null {
  const m = /^arn:aws:sns:([a-z0-9-]+):\d{12}:[A-Za-z0-9_-]+$/.exec(topicArn);
  return m ? m[1]! : null;
}

/** True only for https://sns.<region>.amazonaws.com/... (no port, credentials or other host). */
export function isSnsUrl(value: string | undefined, region: string): boolean {
  if (!value) return false;
  let u: URL;
  try {
    u = new URL(value);
  } catch {
    return false;
  }
  return u.protocol === "https:" && u.hostname === `sns.${region}.amazonaws.com` && u.port === ""
    && u.username === "" && u.password === "";
}

/** The canonical string SNS signs (field order is fixed by SNS). */
export function snsStringToSign(m: SnsEnvelope): string {
  const fields = m.Type === "Notification"
    ? ["Message", "MessageId", ...(m.Subject !== undefined ? ["Subject"] : []), "Timestamp", "TopicArn", "Type"]
    : ["Message", "MessageId", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"];
  return fields.map((f) => `${f}\n${(m as unknown as Record<string, string | undefined>)[f] ?? ""}\n`).join("");
}

// ---------------------------------------------------------------- X.509

interface Tlv { tag: number; start: number; contentStart: number; end: number }

function readTlv(der: Uint8Array, at: number): Tlv {
  const tag = der[at];
  if (tag === undefined) throw new Error("DER: unexpected end");
  let i = at + 1;
  let len = der[i++]!;
  if (len & 0x80) {
    const n = len & 0x7f;
    if (n < 1 || n > 4) throw new Error("DER: bad length");
    len = 0;
    for (let k = 0; k < n; k++) len = len * 256 + der[i++]!;
  }
  const end = i + len;
  if (end > der.length) throw new Error("DER: length past end");
  return { tag, start: at, contentStart: i, end };
}

/** SubjectPublicKeyInfo (DER) from an X.509 certificate (DER). */
export function certificateSpki(cert: Uint8Array): Uint8Array {
  const certificate = readTlv(cert, 0);
  if (certificate.tag !== 0x30) throw new Error("not a certificate");
  const tbs = readTlv(cert, certificate.contentStart);
  if (tbs.tag !== 0x30) throw new Error("no tbsCertificate");
  let i = tbs.contentStart;
  // [0] version (optional), serialNumber, signature, issuer, validity, subject, subjectPublicKeyInfo
  let field = readTlv(cert, i);
  if (field.tag === 0xa0) {
    i = field.end;
    field = readTlv(cert, i);
  }
  for (let skip = 0; skip < 5; skip++) {
    i = field.end;
    field = readTlv(cert, i);
  }
  if (field.tag !== 0x30) throw new Error("no subjectPublicKeyInfo");
  return cert.slice(field.start, field.end);
}

export function pemToDer(pem: string): Uint8Array {
  const m = /-----BEGIN CERTIFICATE-----([\s\S]+?)-----END CERTIFICATE-----/.exec(pem);
  if (!m) throw new Error("no PEM certificate");
  return b64decode(m[1]!);
}

const keyCache = new Map<string, Promise<CryptoKey>>();

/** Testing hook: forget cached signing keys. */
export function clearSnsKeyCache(): void {
  keyCache.clear();
}

async function signingKey(url: string, fetchFn: typeof fetch): Promise<CryptoKey> {
  let key = keyCache.get(url);
  if (!key) {
    key = (async () => {
      // Workers only accept "follow" | "manual" ("error" throws); with "manual"
      // a redirect arrives as a 3xx, which !resp.ok refuses.
      const resp = await fetchFn(url, { redirect: "manual" });
      if (!resp.ok) throw new Error(`signing certificate fetch failed: ${resp.status}`);
      const spki = certificateSpki(pemToDer(await resp.text()));
      return crypto.subtle.importKey("spki", spki as Uint8Array<ArrayBuffer>,
        { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["verify"]);
    })();
    keyCache.set(url, key);
    key.catch(() => keyCache.delete(url)); // don't cache failures
  }
  return key;
}

/**
 * Verify an SNS message signature. The caller must already have checked that
 * TopicArn is the expected topic. Returns false on anything malformed.
 */
export async function verifySnsMessage(m: SnsEnvelope, fetchFn: typeof fetch = fetch): Promise<boolean> {
  if (m.SignatureVersion !== "2") return false;
  const region = topicRegion(m.TopicArn);
  if (!region || !isSnsUrl(m.SigningCertURL, region) || !new URL(m.SigningCertURL).pathname.endsWith(".pem")) {
    return false;
  }
  try {
    const key = await signingKey(m.SigningCertURL, fetchFn);
    return await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, b64decode(m.Signature) as Uint8Array<ArrayBuffer>,
      enc.encode(snsStringToSign(m)));
  } catch {
    return false;
  }
}

// -------------------------------------------------------------- SES events

type Rec = Record<string, unknown>;
const obj = (v: unknown): Rec => (v && typeof v === "object" && !Array.isArray(v) ? (v as Rec) : {});
const arr = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
const s = (v: unknown): string | undefined => (typeof v === "string" && v ? v : undefined);

/** First value of an SES message tag (tags arrive as { name: [values] }). */
export function sesTag(event: unknown, name: string): string | undefined {
  return s(arr(obj(obj(obj(event).mail).tags)[name])[0]);
}

function seconds(...candidates: unknown[]): number | undefined {
  for (const c of candidates) {
    const t = typeof c === "string" ? Date.parse(c) : NaN;
    if (Number.isFinite(t)) return Math.floor(t / 1000);
  }
  return undefined;
}

/**
 * SES event → SendGrid-shaped events for ingestSendgridEvents: one per affected
 * recipient. Event ids are "ses:<SNS MessageId>[:<n>]" (SNS redelivery keeps the
 * MessageId, so duplicates are dropped by the unique sendgrid_event_id).
 *
 *   Delivery                  → delivered   (email_status GOOD)
 *   Bounce, Permanent         → bounce      (BOUNCED; also SES's own suppression-list bounces)
 *   Bounce, Transient/other   → deferred
 *   Complaint                 → spamreport  (SPAM_REPORTED: no more mail)
 *   Send                      → processed
 *   DeliveryDelay             → deferred
 *   Reject (virus)            → rejected    (no status change: not an address problem)
 *   Rendering Failure         → rendering_failure
 *   Open / Click              → open / click (dropped by ingest: not tracked)
 */
export function sesEventToIngestEvents(snsMessageId: string, event: unknown): Rec[] {
  const e = obj(event);
  const type = s(e.eventType) ?? s(e.notificationType);
  const mail = obj(e.mail);
  const bounce = obj(e.bounce);
  const complaint = obj(e.complaint);
  const delivery = obj(e.delivery);
  const delay = obj(e.deliveryDelay);

  let eventType: string;
  let recipients: unknown[] = arr(mail.destination);
  let when: number | undefined;
  const detail: Rec = { ses_event: type };
  const diagnostics = new Map<string, string>();

  switch (type) {
    case "Delivery":
      eventType = "delivered";
      recipients = arr(delivery.recipients);
      when = seconds(delivery.timestamp);
      break;
    case "Bounce": {
      eventType = bounce.bounceType === "Permanent" ? "bounce" : "deferred";
      const bounced = arr(bounce.bouncedRecipients).map(obj);
      recipients = bounced.map((r) => r.emailAddress);
      for (const r of bounced) {
        const addr = s(r.emailAddress);
        const diag = s(r.diagnosticCode);
        if (addr && diag) diagnostics.set(addr, diag.slice(0, 500));
      }
      Object.assign(detail, { bounce_type: s(bounce.bounceType), bounce_subtype: s(bounce.bounceSubType) });
      when = seconds(bounce.timestamp);
      break;
    }
    case "Complaint":
      eventType = "spamreport";
      recipients = arr(complaint.complainedRecipients).map((r) => obj(r).emailAddress);
      Object.assign(detail, { complaint_type: s(complaint.complaintFeedbackType) });
      when = seconds(complaint.timestamp);
      break;
    case "DeliveryDelay":
      eventType = "deferred";
      recipients = arr(delay.delayedRecipients).map((r) => obj(r).emailAddress);
      Object.assign(detail, { delay_type: s(delay.delayType) });
      when = seconds(delay.timestamp);
      break;
    case "Send":
      eventType = "processed";
      break;
    case "Reject":
      eventType = "rejected";
      Object.assign(detail, { reject_reason: s(obj(e.reject).reason) });
      break;
    case "Rendering Failure":
    case "RenderingFailure":
      eventType = "rendering_failure";
      break;
    case "Open":
      eventType = "open";
      break;
    case "Click":
      eventType = "click";
      break;
    default:
      return [];
  }

  const emails = recipients.filter((r): r is string => typeof r === "string" && r.length > 0);
  const base = {
    event: eventType,
    sg_message_id: s(mail.messageId),
    timestamp: when ?? seconds(mail.timestamp),
    template: sesTag(e, "template"),
    env: sesTag(e, "env"),
    provider: "ses",
    ...detail,
  };
  return emails.map((email, i) => ({
    ...base,
    email,
    sg_event_id: emails.length === 1 ? `ses:${snsMessageId}` : `ses:${snsMessageId}:${i}`,
    ...(diagnostics.has(email) ? { diagnostic: diagnostics.get(email) } : {}),
  }));
}
