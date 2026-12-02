/**
 * GET /dl/{key}?exp={unix}&sig={b64url(HMAC-SHA256(DOWNLOAD_SECRET, key + "\n" + exp))}
 *
 * Links are minted by the portal with DOWNLOAD_LINK_MODE=edge
 * (backend/app/services/download_service.py::_generate_edge_link) and served
 * here straight from the R2 binding: no boto3 presigning, no R2 API keys in
 * the URL, and the bucket stays private.
 */
import { b64urlEncode, hmacSha256, timingSafeEqual } from "../../../packages/shared/src";

export interface DownloadEnv {
  DOWNLOADS: R2Bucket;
  DOWNLOAD_SECRET?: string;
}

export async function signDownload(secret: string, key: string, exp: number): Promise<string> {
  return b64urlEncode(await hmacSha256(secret, `${key}\n${exp}`));
}

const text = (status: number, body: string) =>
  new Response(body, { status, headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" } });

export async function handleDownload(request: Request, env: DownloadEnv, nowSeconds = Math.floor(Date.now() / 1000)): Promise<Response> {
  if (request.method !== "GET" && request.method !== "HEAD") return text(405, "Method not allowed");
  if (!env.DOWNLOAD_SECRET) return text(503, "Downloads not configured");

  const url = new URL(request.url);
  let key: string;
  try {
    key = decodeURIComponent(url.pathname.slice("/dl/".length));
  } catch {
    return text(400, "Bad path");
  }
  const exp = url.searchParams.get("exp") ?? "";
  const sig = url.searchParams.get("sig") ?? "";
  if (!key || key.includes("..") || !/^\d+$/.test(exp) || !sig) return text(403, "Invalid link");
  if (Number(exp) < nowSeconds) return text(410, "Link expired");
  if (!timingSafeEqual(await signDownload(env.DOWNLOAD_SECRET, key, Number(exp)), sig)) return text(403, "Invalid link");

  const object = request.method === "HEAD" ? await env.DOWNLOADS.head(key) : await env.DOWNLOADS.get(key);
  if (!object) return text(404, "Not found");

  const headers = new Headers();
  object.writeHttpMetadata(headers);
  headers.set("ETag", object.httpEtag);
  headers.set("Cache-Control", "private, no-store");
  headers.set("X-Content-Type-Options", "nosniff");
  if (!headers.has("Content-Disposition")) {
    const filename = key.split("/").pop()!.replace(/["\\\r\n]/g, "_");
    headers.set("Content-Disposition", `attachment; filename="${filename}"`);
  }
  const body = "body" in object ? (object as R2ObjectBody).body : null;
  return new Response(request.method === "HEAD" ? null : body, { status: 200, headers });
}
