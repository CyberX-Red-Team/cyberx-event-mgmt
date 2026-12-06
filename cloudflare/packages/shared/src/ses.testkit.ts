/** Test helpers: sign SNS messages with the TEST-ONLY key in test-vectors/sns_test_signer.json. */
import signer from "../test-vectors/sns_test_signer.json";
import { b64decode, b64encode } from "./crypto";
import { snsStringToSign, type SnsEnvelope } from "./ses";

export const TOPIC = "arn:aws:sns:us-east-2:182313260927:cyberx-ses-events-staging";
export const CERT_URL = "https://sns.us-east-2.amazonaws.com/SimpleNotificationService-test.pem";

/** Sign an SNS envelope with the TEST-ONLY key (SignatureVersion 2). */
export async function signSns(fields: Omit<SnsEnvelope, "Signature" | "SignatureVersion" | "SigningCertURL"> &
  Partial<Pick<SnsEnvelope, "SigningCertURL">>): Promise<SnsEnvelope> {
  const msg = { SignatureVersion: "2", SigningCertURL: CERT_URL, Signature: "", ...fields } as SnsEnvelope;
  const key = await crypto.subtle.importKey("pkcs8", b64decode(signer.private_key_pkcs8_b64) as Uint8Array<ArrayBuffer>,
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["sign"]);
  const sig = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, new TextEncoder().encode(snsStringToSign(msg)));
  msg.Signature = b64encode(new Uint8Array(sig));
  return msg;
}

/** Like workerd: fetch() throws for a redirect mode other than "follow" or "manual". */
export function assertWorkersRedirect(init?: RequestInit): void {
  if (init?.redirect !== undefined && init.redirect !== "follow" && init.redirect !== "manual") {
    throw new TypeError(`Invalid redirect value, must be one of "follow" or "manual"`);
  }
}

export function certFetch(log: string[] = []): typeof fetch {
  return (async (input: RequestInfo | URL, init?: RequestInit) => {
    assertWorkersRedirect(init);
    const url = String(input);
    log.push(url);
    if (url === CERT_URL) return new Response(signer.cert_pem);
    return new Response("not found", { status: 404 });
  }) as typeof fetch;
}

export const notification = (message: unknown, id = "11111111-2222-3333-4444-555555555555") => signSns({
  Type: "Notification", MessageId: id, TopicArn: TOPIC, Message: JSON.stringify(message),
  Timestamp: "2026-12-06T03:00:00.000Z",
});
