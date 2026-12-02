import { describe, expect, it } from "vitest";
import vectors from "../test-vectors/webhook_signatures.json";
import {
  b64decode,
  b64urlEncode,
  derToRawEcdsa,
  isFreshTimestamp,
  timingSafeEqual,
  verifyKeycloakSignature,
  verifySendgridSignature,
} from "./crypto";

const enc = new TextEncoder();

describe("SendGrid ECDSA verification (Python-generated DER signatures)", () => {
  for (const [i, c] of vectors.sendgrid.cases.entries()) {
    it(`case ${i}: ${c.valid ? "valid" : (c as { _why?: string })._why}`, async () => {
      expect(await verifySendgridSignature(vectors.sendgrid.public_key, c.signature, c.timestamp, enc.encode(c.body))).toBe(c.valid);
    });
  }

  it("rejects missing inputs and a garbage key", async () => {
    const c = vectors.sendgrid.cases[0]!;
    expect(await verifySendgridSignature("", c.signature, c.timestamp, enc.encode(c.body))).toBe(false);
    expect(await verifySendgridSignature(vectors.sendgrid.public_key, "", c.timestamp, enc.encode(c.body))).toBe(false);
    expect(await verifySendgridSignature("AAAA", c.signature, c.timestamp, enc.encode(c.body))).toBe(false);
  });
});

describe("derToRawEcdsa", () => {
  it("left-pads short integers and strips sign bytes", () => {
    // SEQUENCE { INTEGER 0x00 0xff..(32 bytes), INTEGER 0x01 }
    const r = [0x00, ...new Array(32).fill(0xff)];
    const der = new Uint8Array([0x30, 2 + r.length + 3, 0x02, r.length, ...r, 0x02, 0x01, 0x01]);
    const raw = derToRawEcdsa(der);
    expect(raw.length).toBe(64);
    expect(raw[0]).toBe(0xff);
    expect(raw[63]).toBe(0x01);
    expect(raw[32]).toBe(0x00);
  });

  it("throws on non-DER input", () => {
    expect(() => derToRawEcdsa(new Uint8Array([1, 2, 3]))).toThrow();
  });
});

describe("Keycloak HMAC verification", () => {
  for (const [i, c] of vectors.keycloak.cases.entries()) {
    it(`case ${i} (${c.valid ? "valid" : "invalid"})`, async () => {
      expect(await verifyKeycloakSignature(vectors.keycloak.secret, c.signature, enc.encode(c.body))).toBe(c.valid);
    });
  }
  it("fails closed without a secret", async () => {
    const c = vectors.keycloak.cases[0]!;
    expect(await verifyKeycloakSignature("", c.signature, enc.encode(c.body))).toBe(false);
  });
});

describe("helpers", () => {
  it("timestamp freshness matches the Python window", () => {
    expect(isFreshTimestamp("1000", 1000)).toBe(true);
    expect(isFreshTimestamp("400", 1000)).toBe(true); // 600s old
    expect(isFreshTimestamp("399", 1000)).toBe(false);
    expect(isFreshTimestamp("1060", 1000)).toBe(true); // 60s skew
    expect(isFreshTimestamp("1061", 1000)).toBe(false);
    expect(isFreshTimestamp("abc", 1000)).toBe(false);
  });

  it("timingSafeEqual", () => {
    expect(timingSafeEqual("abc", "abc")).toBe(true);
    expect(timingSafeEqual("abc", "abd")).toBe(false);
    expect(timingSafeEqual("abc", "abcd")).toBe(false);
  });

  it("base64 round trips and rejects junk", () => {
    expect(b64urlEncode(b64decode("+/+/"))).toBe("-_-_");
    expect(() => b64decode("not base64!!")).toThrow();
  });
});
