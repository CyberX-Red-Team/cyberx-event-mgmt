import { describe, expect, it, beforeEach } from "vitest";
import signer from "../test-vectors/sns_test_signer.json";
import { parseEvents } from "./sendgrid";
import {
  certificateSpki,
  clearSnsKeyCache,
  isSnsUrl,
  parseSnsEnvelope,
  pemToDer,
  sesEventToIngestEvents,
  snsStringToSign,
  topicRegion,
  verifySnsMessage,
} from "./ses";
import { CERT_URL, TOPIC, certFetch, notification, signSns } from "./ses.testkit";

const mail = (tags: Record<string, string[]> = { env: ["staging"], template: ["password_reset"] }) => ({
  timestamp: "2026-12-06T02:59:58.000Z",
  messageId: "0100018c-ses-msg",
  destination: ["pat@example.org"],
  tags,
  commonHeaders: { subject: "Reset your password", to: ["pat@example.org"] },
});

beforeEach(() => clearSnsKeyCache());

describe("SNS signature", () => {
  it("accepts a correctly signed notification and caches the certificate", async () => {
    const fetched: string[] = [];
    const msg = await notification({ eventType: "Delivery" });
    expect(await verifySnsMessage(msg, certFetch(fetched))).toBe(true);
    expect(await verifySnsMessage(msg, certFetch(fetched))).toBe(true);
    expect(fetched).toEqual([CERT_URL]);
  });

  it("signs the Subject when present, and subscription fields for confirmations", async () => {
    const withSubject = await signSns({ Type: "Notification", MessageId: "m", TopicArn: TOPIC, Message: "x",
      Subject: "s", Timestamp: "t" });
    expect(snsStringToSign(withSubject)).toBe("Message\nx\nMessageId\nm\nSubject\ns\nTimestamp\nt\nTopicArn\n" +
      `${TOPIC}\nType\nNotification\n`);
    const confirm = await signSns({ Type: "SubscriptionConfirmation", MessageId: "m", TopicArn: TOPIC, Message: "x",
      Timestamp: "t", Token: "tok", SubscribeURL: "https://sns.us-east-2.amazonaws.com/?Action=ConfirmSubscription" });
    expect(snsStringToSign(confirm)).toContain("SubscribeURL\nhttps://sns.us-east-2.amazonaws.com/?Action=ConfirmSubscription\nTimestamp\nt\nToken\ntok\n");
    expect(await verifySnsMessage(confirm, certFetch())).toBe(true);
  });

  it("fetches the certificate without following redirects, as Workers allow", async () => {
    const msg = await notification({ eventType: "Delivery" });
    const modes: Array<string | undefined> = [];
    const redirecting = (async (_input: RequestInfo | URL, init?: RequestInit) => {
      modes.push(init?.redirect);
      return new Response(null, { status: 302, headers: { Location: "https://evil.example/x.pem" } });
    }) as typeof fetch;
    expect(await verifySnsMessage(msg, redirecting)).toBe(false);
    expect(modes).toEqual(["manual"]);
  });

  it("rejects a tampered message", async () => {
    const msg = await notification({ eventType: "Delivery" });
    expect(await verifySnsMessage({ ...msg, Message: msg.Message.replace("Delivery", "Bounce") }, certFetch())).toBe(false);
  });

  it("refuses SignatureVersion 1 (SHA1)", async () => {
    const msg = await notification({ eventType: "Delivery" });
    expect(await verifySnsMessage({ ...msg, SignatureVersion: "1" }, certFetch())).toBe(false);
  });

  it.each([
    "http://sns.us-east-2.amazonaws.com/SimpleNotificationService-test.pem",
    "https://sns.us-east-1.amazonaws.com/SimpleNotificationService-test.pem",
    "https://sns.us-east-2.amazonaws.com.evil.example/x.pem",
    "https://evil.example/sns.us-east-2.amazonaws.com/x.pem",
    "https://sns.us-east-2.amazonaws.com:8443/x.pem",
    "https://user@sns.us-east-2.amazonaws.com/x.pem",
    "https://sns.us-east-2.amazonaws.com/not-a-cert.txt",
  ])("never fetches a signing certificate from %s", async (url) => {
    const fetched: string[] = [];
    const msg = await signSns({ Type: "Notification", MessageId: "m", TopicArn: TOPIC, Message: "{}",
      Timestamp: "t", SigningCertURL: url });
    expect(await verifySnsMessage(msg, certFetch(fetched))).toBe(false);
    expect(fetched).toEqual([]);
  });

  it("parses envelopes, topic regions and SNS URLs strictly", () => {
    expect(parseSnsEnvelope("[]")).toBeNull();
    expect(parseSnsEnvelope('{"Type":"Notification"}')).toBeNull();
    expect(topicRegion(TOPIC)).toBe("us-east-2");
    expect(topicRegion("arn:aws:sns:us-east-2:123:t")).toBeNull();
    expect(isSnsUrl("https://sns.us-east-2.amazonaws.com/?Action=ConfirmSubscription", "us-east-2")).toBe(true);
    expect(isSnsUrl(undefined, "us-east-2")).toBe(false);
  });

  it("extracts the public key from the certificate", async () => {
    const spki = certificateSpki(pemToDer(signer.cert_pem));
    const key = await crypto.subtle.importKey("spki", spki as Uint8Array<ArrayBuffer>,
      { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, true, ["verify"]);
    expect(key.type).toBe("public");
  });
});

describe("SES event mapping", () => {
  const id = "sns-1";

  it("maps a delivery to delivered with tags, message id and event time", () => {
    const [e] = sesEventToIngestEvents(id, {
      eventType: "Delivery", mail: mail(),
      delivery: { timestamp: "2026-12-06T03:00:01.000Z", recipients: ["pat@example.org"], smtpResponse: "250 ok" },
    });
    expect(e).toEqual({
      email: "pat@example.org", event: "delivered", sg_event_id: "ses:sns-1", sg_message_id: "0100018c-ses-msg",
      timestamp: Date.parse("2026-12-06T03:00:01.000Z") / 1000, template: "password_reset", env: "staging",
      provider: "ses", ses_event: "Delivery",
    });
    // Headers and subject from the SES event are not carried along.
    expect(JSON.stringify(e)).not.toContain("Reset your password");
  });

  it("splits a permanent bounce from a transient one and keeps the diagnostic", () => {
    const hard = sesEventToIngestEvents(id, {
      eventType: "Bounce", mail: mail(),
      bounce: { bounceType: "Permanent", bounceSubType: "OnAccountSuppressionList", timestamp: "2026-12-06T03:00:02Z",
        bouncedRecipients: [{ emailAddress: "pat@example.org", diagnosticCode: "Amazon SES did not send the message" }] },
    });
    expect(hard[0]).toMatchObject({ event: "bounce", bounce_type: "Permanent", bounce_subtype: "OnAccountSuppressionList",
      diagnostic: "Amazon SES did not send the message" });
    const soft = sesEventToIngestEvents(id, {
      eventType: "Bounce", mail: mail(),
      bounce: { bounceType: "Transient", bounceSubType: "MailboxFull", bouncedRecipients: [{ emailAddress: "pat@example.org" }] },
    });
    expect(soft[0]).toMatchObject({ event: "deferred", bounce_type: "Transient" });
  });

  it("maps complaints, sends, delays, rejects and rendering failures", () => {
    const map = (event: Record<string, unknown>) => sesEventToIngestEvents(id, { mail: mail(), ...event })[0]?.event;
    expect(map({ eventType: "Complaint", complaint: { complainedRecipients: [{ emailAddress: "pat@example.org" }] } }))
      .toBe("spamreport");
    expect(map({ eventType: "Send", send: {} })).toBe("processed");
    expect(map({ eventType: "DeliveryDelay", deliveryDelay: { delayType: "MailboxFull",
      delayedRecipients: [{ emailAddress: "pat@example.org" }] } })).toBe("deferred");
    expect(map({ eventType: "Reject", reject: { reason: "Bad content" } })).toBe("rejected");
    expect(map({ eventType: "Rendering Failure", failure: {} })).toBe("rendering_failure");
    expect(map({ notificationType: "Delivery", delivery: { recipients: ["pat@example.org"] } })).toBe("delivered");
    expect(sesEventToIngestEvents(id, { eventType: "Subscription", mail: mail() })).toEqual([]);
    expect(sesEventToIngestEvents(id, "nonsense")).toEqual([]);
  });

  it("gives each recipient its own event id", () => {
    const events = sesEventToIngestEvents(id, {
      eventType: "Bounce", mail: mail(),
      bounce: { bounceType: "Permanent", bouncedRecipients: [{ emailAddress: "a@example.org" }, { emailAddress: "b@example.org" }] },
    });
    expect(events.map((e) => e.sg_event_id)).toEqual(["ses:sns-1:0", "ses:sns-1:1"]);
  });

  it("produces events the existing ingest accepts; opens and clicks stay untracked", () => {
    const delivered = sesEventToIngestEvents(id, { eventType: "Delivery", mail: mail(), delivery: { recipients: ["pat@example.org"] } });
    const opened = sesEventToIngestEvents("sns-2", { eventType: "Open", mail: mail() });
    const parsed = parseEvents([...delivered, ...opened]);
    expect(parsed.ignored).toBe(1);
    expect(parsed.skipped).toBe(0);
    expect(parsed.events[0]).toMatchObject({ eventType: "delivered", sgEventId: "ses:sns-1", sgMessageId: "0100018c-ses-msg",
      templateName: "password_reset", emailNormalized: "pat@example.org" });
  });
});
