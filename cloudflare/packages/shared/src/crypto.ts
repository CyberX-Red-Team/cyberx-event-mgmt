/**
 * WebCrypto helpers for webhook verification and signed links.
 * Runs unchanged in Workers and Node >= 22 (global crypto.subtle).
 */

const enc = new TextEncoder();

export function b64decode(value: string): Uint8Array {
  // Accept standard and URL-safe alphabets, with or without padding.
  const normalized = value.replace(/-/g, "+").replace(/_/g, "/").replace(/\s+/g, "");
  if (!/^[A-Za-z0-9+/]*={0,2}$/.test(normalized)) throw new Error("invalid base64");
  const padded = normalized + "=".repeat((4 - (normalized.length % 4)) % 4);
  const bin = atob(padded);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export function b64encode(bytes: Uint8Array): string {
  let bin = "";
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin);
}

export function b64urlEncode(bytes: Uint8Array): string {
  return b64encode(bytes).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export function hex(bytes: Uint8Array): string {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Constant-time comparison of two strings (length leak only). */
export function timingSafeEqual(a: string, b: string): boolean {
  const ab = enc.encode(a);
  const bb = enc.encode(b);
  let diff = ab.length ^ bb.length;
  const n = Math.max(ab.length, bb.length);
  for (let i = 0; i < n; i++) diff |= (ab[i] ?? 0) ^ (bb[i] ?? 0);
  return diff === 0;
}

function concat(...parts: Uint8Array[]): Uint8Array {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let off = 0;
  for (const p of parts) {
    out.set(p, off);
    off += p.length;
  }
  return out;
}

/** Copy into a fresh ArrayBuffer-backed view (satisfies BufferSource typing). */
function buf(bytes: Uint8Array): Uint8Array<ArrayBuffer> {
  const out = new Uint8Array(new ArrayBuffer(bytes.length));
  out.set(bytes);
  return out;
}

/**
 * Convert an ASN.1 DER ECDSA signature (SEQUENCE { INTEGER r, INTEGER s }),
 * which is what SendGrid sends, into the fixed-width r||s form WebCrypto expects.
 */
export function derToRawEcdsa(der: Uint8Array, size = 32): Uint8Array {
  let i = 0;
  if (der[i++] !== 0x30) throw new Error("not a DER sequence");
  let len = der[i++]!;
  if (len & 0x80) {
    const n = len & 0x7f;
    len = 0;
    for (let k = 0; k < n; k++) len = (len << 8) | der[i++]!;
  }
  if (i + len !== der.length) throw new Error("bad DER length");
  const readInt = (): Uint8Array => {
    if (der[i++] !== 0x02) throw new Error("expected INTEGER");
    const l = der[i++]!;
    let v = der.slice(i, i + l);
    i += l;
    while (v.length > size && v[0] === 0) v = v.slice(1); // strip sign padding
    if (v.length > size) throw new Error("integer too large");
    const out = new Uint8Array(size);
    out.set(v, size - v.length);
    return out;
  };
  const r = readInt();
  const s = readInt();
  return concat(r, s);
}

/**
 * Verify a SendGrid Event Webhook signature (ECDSA P-256 / SHA-256 over
 * timestamp || raw body). `publicKeyB64` is the base64 DER (SPKI) key from
 * the SendGrid dashboard. Returns false on any malformed input.
 */
export async function verifySendgridSignature(
  publicKeyB64: string,
  signatureB64: string,
  timestamp: string,
  rawBody: Uint8Array,
): Promise<boolean> {
  if (!publicKeyB64 || !signatureB64 || !timestamp) return false;
  try {
    const key = await crypto.subtle.importKey(
      "spki",
      buf(b64decode(publicKeyB64)),
      { name: "ECDSA", namedCurve: "P-256" },
      false,
      ["verify"],
    );
    const raw = derToRawEcdsa(b64decode(signatureB64));
    return await crypto.subtle.verify(
      { name: "ECDSA", hash: "SHA-256" },
      key,
      buf(raw),
      buf(concat(enc.encode(timestamp), rawBody)),
    );
  } catch {
    return false;
  }
}

export async function hmacSha256(secret: string, data: Uint8Array | string): Promise<Uint8Array> {
  const key = await crypto.subtle.importKey(
    "raw",
    buf(enc.encode(secret)),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const bytes = typeof data === "string" ? enc.encode(data) : data;
  return new Uint8Array(await crypto.subtle.sign("HMAC", key, buf(bytes)));
}

/**
 * Verify the p2-inc/keycloak-events HMAC-SHA256 signature. Accepts hex or
 * base64, with an optional "sha256=" prefix (same as the Python handler).
 */
export async function verifyKeycloakSignature(
  secret: string,
  signature: string,
  rawBody: Uint8Array,
): Promise<boolean> {
  if (!secret || !signature) return false;
  const sig = signature.startsWith("sha256=") ? signature.slice(7) : signature;
  const mac = await hmacSha256(secret, rawBody);
  // Evaluate both comparisons so timing doesn't reveal which format matched.
  const hexOk = timingSafeEqual(hex(mac), sig);
  const b64Ok = timingSafeEqual(b64encode(mac), sig);
  return hexOk || b64Ok;
}

/** SendGrid replay protection: same window as the Python handler. */
export function isFreshTimestamp(timestamp: string, nowSeconds: number, maxAge = 600, maxSkew = 60): boolean {
  if (!/^\d+$/.test(timestamp)) return false;
  const age = nowSeconds - Number(timestamp);
  return age >= -maxSkew && age <= maxAge;
}
