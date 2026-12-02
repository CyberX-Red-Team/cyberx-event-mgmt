import { describe, expect, it } from "vitest";
import { handleDownload, signDownload } from "./downloads";
import { handle, routingPath, type Env } from "./handler";
import { readSessionCookie, validateSession } from "./session";

const SECRET = "dl-secret";

function bucket(objects: Record<string, string>): R2Bucket {
  const obj = (key: string) => {
    const body = objects[key]!;
    return {
      key,
      httpEtag: '"etag"',
      body: new Response(body).body,
      writeHttpMetadata: (h: Headers) => h.set("Content-Type", "application/pdf"),
    };
  };
  return {
    get: async (k: string) => (k in objects ? obj(k) : null),
    head: async (k: string) => (k in objects ? { ...obj(k), body: undefined } : null),
  } as unknown as R2Bucket;
}

async function link(key: string, exp: number, secret = SECRET) {
  const sig = await signDownload(secret, key, exp);
  return `https://events.example/dl/${key.split("/").map(encodeURIComponent).join("/")}?exp=${exp}&sig=${sig}`;
}

describe("signed downloads", () => {
  const env = { DOWNLOADS: bucket({ "cpe/2026/cert 1.pdf": "%PDF" }), DOWNLOAD_SECRET: SECRET };

  it("serves a validly signed object from R2", async () => {
    const resp = await handleDownload(new Request(await link("cpe/2026/cert 1.pdf", 2000)), env, 1000);
    expect(resp.status).toBe(200);
    expect(await resp.text()).toBe("%PDF");
    expect(resp.headers.get("Content-Disposition")).toBe('attachment; filename="cert 1.pdf"');
    expect(resp.headers.get("Cache-Control")).toBe("private, no-store");
  });

  it("matches the Python signer (download_service._generate_edge_link)", async () => {
    // Python: base64url(HMAC-SHA256(b"dl-secret", b"cpe/2026/cert 1.pdf\n2000")) without padding
    const { createHmac } = await import("node:crypto");
    const expected = createHmac("sha256", SECRET).update("cpe/2026/cert 1.pdf\n2000").digest("base64url");
    expect(await signDownload(SECRET, "cpe/2026/cert 1.pdf", 2000)).toBe(expected);
  });

  it("rejects expired, tampered, traversal and unsigned links", async () => {
    expect((await handleDownload(new Request(await link("cpe/2026/cert 1.pdf", 999)), env, 1000)).status).toBe(410);
    const good = new URL(await link("cpe/2026/cert 1.pdf", 2000));
    good.searchParams.set("exp", "2001");
    expect((await handleDownload(new Request(good), env, 1000)).status).toBe(403);
    expect((await handleDownload(new Request(await link("../secret", 2000)), env, 1000)).status).toBe(403);
    expect((await handleDownload(new Request("https://e/dl/cpe/x.pdf"), env, 1000)).status).toBe(403);
    expect((await handleDownload(new Request(await link("cpe/2026/cert 1.pdf", 2000, "other")), env, 1000)).status).toBe(403);
  });

  it("404 for missing objects, 503 when unconfigured, HEAD has no body", async () => {
    expect((await handleDownload(new Request(await link("nope.pdf", 2000)), env, 1000)).status).toBe(404);
    expect((await handleDownload(new Request(await link("a", 2000)), { ...env, DOWNLOAD_SECRET: "" }, 1000)).status).toBe(503);
    const head = await handleDownload(new Request(await link("cpe/2026/cert 1.pdf", 2000), { method: "HEAD" }), env, 1000);
    expect(head.status).toBe(200);
    expect(head.body).toBeNull();
  });
});

function portal(respond: (req: Request) => Response | Promise<Response>, seen: Request[] = []): Fetcher {
  return { fetch: async (req: Request) => { seen.push(req); return respond(req); } } as unknown as Fetcher;
}

const baseEnv = (over: Partial<Env> = {}): Env => ({
  PORTAL: portal(() => new Response("ok", { headers: { "X-CyberX-App": "1" } })),
  DOWNLOADS: bucket({}),
  DOWNLOAD_SECRET: SECRET,
  ...over,
});

describe("edge routing", () => {
  it("never exposes /api/internal", async () => {
    const seen: Request[] = [];
    const resp = await handle(new Request("https://e/api/internal/jobs/x", { method: "POST" }), baseEnv({ PORTAL: portal(() => new Response("x"), seen) }));
    expect(resp.status).toBe(404);
    expect(seen).toHaveLength(0);
  });

  it("proxies with the real client IP", async () => {
    const seen: Request[] = [];
    const req = new Request("https://events.example/dashboard", { headers: { "CF-Connecting-IP": "203.0.113.9", "X-Forwarded-For": "1.2.3.4" } });
    await handle(req, baseEnv({ PORTAL: portal(() => new Response("ok"), seen) }));
    expect(seen[0]!.headers.get("X-Forwarded-For")).toBe("203.0.113.9");
    expect(seen[0]!.headers.get("X-Forwarded-Proto")).toBe("https");
  });

  it("serves the maintenance page when the container is unreachable", async () => {
    const html = await handle(
      new Request("https://e/", { headers: { Accept: "text/html" } }),
      baseEnv({ PORTAL: portal(() => { throw new Error("connection refused"); }) }),
    );
    expect(html.status).toBe(503);
    expect(html.headers.get("Content-Type")).toContain("text/html");
    const api = await handle(new Request("https://e/api/x"), baseEnv({ PORTAL: portal(() => new Response("", { status: 502 })) }));
    expect(api.status).toBe(503);
    expect(await api.json()).toEqual({ detail: "Service temporarily unavailable" });
  });

  it("passes the app's own 503s through untouched", async () => {
    const resp = await handle(
      new Request("https://e/api/admin/cpe/issue", { method: "POST" }),
      baseEnv({ PORTAL: portal(() => new Response('{"detail":"Gotenberg not ready"}', { status: 503, headers: { "X-CyberX-App": "1" } })) }),
    );
    expect(await resp.text()).toContain("Gotenberg");
  });

  it("MAINTENANCE_MODE short-circuits everything but /health", async () => {
    expect((await handle(new Request("https://e/login"), baseEnv({ MAINTENANCE_MODE: "true" }))).status).toBe(503);
    expect((await handle(new Request("https://e/health"), baseEnv({ MAINTENANCE_MODE: "true" }))).status).toBe(200);
  });

  it("rate-limits login per IP", async () => {
    let calls = 0;
    const limiter = { limit: async () => ({ success: ++calls <= 2 }) } as unknown as RateLimit;
    const env = baseEnv({ LOGIN_RATE_LIMITER: limiter });
    const login = () => new Request("https://e/api/auth/login", { method: "POST", headers: { "CF-Connecting-IP": "198.51.100.1" } });
    expect((await handle(login(), env)).status).toBe(200);
    expect((await handle(login(), env)).status).toBe(200);
    expect((await handle(login(), env)).status).toBe(429);
    // GETs and other paths are not limited
    expect((await handle(new Request("https://e/api/auth/login"), env)).status).toBe(200);
  });

  it("serves /static from assets, falling back to the portal", async () => {
    const assets = { fetch: async (r: Request) => (new URL(r.url).pathname === "/css/app.css" ? new Response("css") : new Response("", { status: 404 })) } as unknown as Fetcher;
    expect(await (await handle(new Request("https://e/static/css/app.css"), baseEnv({ ASSETS: assets }))).text()).toBe("css");
    expect(await (await handle(new Request("https://e/static/other.js"), baseEnv({ ASSETS: assets }))).text()).toBe("ok");
  });
});

describe("session helper", () => {
  it("reads the cookie and validates via the query", async () => {
    const req = new Request("https://e/", { headers: { Cookie: "a=1; session_token=tok123; csrf_token=x" } });
    expect(readSessionCookie(req)).toBe("tok123");
    expect(await validateSession("tok123", async (t) => (t === "tok123" ? [{ user_id: 5, role: "admin" }] : []))).toEqual({ userId: 5, role: "admin" });
    expect(await validateSession("other", async () => [])).toBeNull();
    expect(await validateSession(null, async () => [{ user_id: 1, role: null }])).toBeNull();
  });
});

describe("encoded paths can't bypass edge checks (review finding 3)", () => {
  it("routingPath decodes like uvicorn and collapses slashes", () => {
    expect(routingPath("/api/auth/%6Cogin")).toBe("/api/auth/login");
    expect(routingPath("/api%2Finternal/jobs")).toBe("/api/internal/jobs");
    expect(routingPath("//api///internal")).toBe("/api/internal");
    expect(routingPath("/bad%zz")).toBeNull();
  });

  it("blocks encoded /api/internal variants", async () => {
    const seen: Request[] = [];
    const env = baseEnv({ PORTAL: portal(() => new Response("leaked"), seen) });
    for (const p of ["/api/%69nternal/jobs", "/api%2Finternal/jobs/x", "/api//internal/jobs", "/%61pi/internal"]) {
      expect((await handle(new Request(`https://e${p}`, { method: "POST" }), env)).status).toBe(404);
    }
    expect(seen).toHaveLength(0);
  });

  it("rate-limits encoded login paths", async () => {
    let calls = 0;
    const limiter = { limit: async () => ({ success: ++calls <= 1 }) } as unknown as RateLimit;
    const env = baseEnv({ LOGIN_RATE_LIMITER: limiter });
    const post = (p: string) => new Request(`https://e${p}`, { method: "POST", headers: { "CF-Connecting-IP": "198.51.100.2" } });
    expect((await handle(post("/api/auth/login"), env)).status).toBe(200);
    expect((await handle(post("/api/auth/%6Cogin"), env)).status).toBe(429);
  });

  it("rejects undecodable paths", async () => {
    expect((await handle(new Request("https://e/x%zz"), baseEnv())).status).toBe(400);
  });
});
