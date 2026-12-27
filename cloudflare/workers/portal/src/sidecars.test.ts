import { describe, expect, it } from "vitest";
import { SidecarRouter, StepCAContainer, type Env } from "./index";
import { routeSidecarRequest, stepcaContainerEnv, STEPCA_NAME, type SidecarDeps, type StepCAControl } from "./sidecars";

class FakeCA implements StepCAControl {
  env: Record<string, string> | null = null;
  stopped = 0;
  removed = 0;
  fetched: string[] = [];
  async configure(env: Record<string, string>) { this.env = env; }
  async status() { return { configured: this.env !== null, running: false }; }
  async stop() { this.stopped++; }
  async remove() { this.removed++; this.env = null; }
  async fetch(req: Request) { this.fetched.push(new URL(req.url).pathname); return new Response("ca"); }
}

function deps() {
  const cas = new Map<string, FakeCA>();
  const gotenberg: string[] = [];
  const d: SidecarDeps = {
    gotenberg: () => ({ fetch: async (r: Request) => { gotenberg.push(new URL(r.url).pathname); return new Response("pdf"); } }),
    stepca: (name) => { if (!cas.has(name)) cas.set(name, new FakeCA()); return cas.get(name)!; },
  };
  return { d, cas, gotenberg };
}

const req = (url: string, init?: RequestInit) => new Request(url, init);

describe("routeSidecarRequest", () => {
  it("routes Gotenberg conversions", async () => {
    const { d, gotenberg } = deps();
    const r = await routeSidecarRequest(req("http://gotenberg.cyberx.internal/forms/libreoffice/convert", { method: "POST" }), d);
    expect(await r.text()).toBe("pdf");
    expect(gotenberg).toEqual(["/forms/libreoffice/convert"]);
  });

  it("routes step-ca traffic to the chain's container", async () => {
    const { d, cas } = deps();
    const r = await routeSidecarRequest(req("http://cyberx-stepca-chiton.cyberx.internal/1.0/sign", { method: "POST" }), d);
    expect(await r.text()).toBe("ca");
    expect(cas.get("cyberx-stepca-chiton")!.fetched).toEqual(["/1.0/sign"]);
  });

  it("control API: create, status, stop, delete", async () => {
    const { d, cas } = deps();
    const create = await routeSidecarRequest(req("http://sidecars.cyberx.internal/stepca/cyberx-stepca-a1", {
      method: "POST", body: JSON.stringify({ env: { STEPCA_ROOT_CERT_B64: "eA==", STEPCA_PROVISIONER_NAME: "cyberx" } }),
    }), d);
    expect(await create.json()).toEqual({ id: "cyberx-stepca-a1", url: "http://cyberx-stepca-a1.cyberx.internal" });
    expect(cas.get("cyberx-stepca-a1")!.env).toEqual({ STEPCA_ROOT_CERT_B64: "eA==", STEPCA_PROVISIONER_NAME: "cyberx" });
    expect(await (await routeSidecarRequest(req("http://sidecars.cyberx.internal/stepca/cyberx-stepca-a1/status"), d)).json())
      .toEqual({ id: "cyberx-stepca-a1", configured: true, running: false });
    expect((await routeSidecarRequest(req("http://sidecars.cyberx.internal/stepca/cyberx-stepca-a1/stop", { method: "POST" }), d)).status).toBe(200);
    expect(cas.get("cyberx-stepca-a1")!.stopped).toBe(1);
    expect((await routeSidecarRequest(req("http://sidecars.cyberx.internal/stepca/cyberx-stepca-a1", { method: "DELETE" }), d)).status).toBe(200);
    expect(cas.get("cyberx-stepca-a1")!.removed).toBe(1);
  });

  it("rejects bad names, bad env and unknown hosts/methods", async () => {
    const { d } = deps();
    const post = (path: string, body: unknown) => routeSidecarRequest(req(`http://sidecars.cyberx.internal${path}`, { method: "POST", body: JSON.stringify(body) }), d);
    expect((await post("/stepca/not-a-stepca", { env: {} })).status).toBe(404);
    expect((await post("/stepca/cyberx-stepca-ok", { env: { lower: "x" } })).status).toBe(400);
    expect((await post("/stepca/cyberx-stepca-ok", { env: { A: 1 } })).status).toBe(400);
    expect((await routeSidecarRequest(req("http://sidecars.cyberx.internal/stepca/cyberx-stepca-ok", { method: "POST", body: "{" }), d)).status).toBe(400);
    expect((await routeSidecarRequest(req("http://sidecars.cyberx.internal/stepca/cyberx-stepca-ok", { method: "PUT" }), d)).status).toBe(405);
    expect((await routeSidecarRequest(req("http://evil.cyberx.internal/x"), d)).status).toBe(404);
    expect((await routeSidecarRequest(req("http://example.com/x"), d)).status).toBe(404);
  });

  it("STEPCA_NAME accepts the app's service names only", () => {
    expect(STEPCA_NAME.test("cyberx-stepca-chiton")).toBe(true);
    expect(STEPCA_NAME.test("cyberx-stepca-" + "a".repeat(40))).toBe(true);
    for (const bad of ["cyberx-stepca-", "cyberx-stepca-Bad", "cyberx-stepca-a.b", "stepca-x", "cyberx-stepca-x-"]) {
      expect(STEPCA_NAME.test(bad)).toBe(false);
    }
  });

  it("step-ca env pins PORT and the relay port", () => {
    expect(stepcaContainerEnv({ PORT: "9999", STEPCA_PROVISIONER_NAME: "cyberx" })).toEqual({
      PORT: "10000", STEPCA_PLAIN_PROXY_PORT: "8080", STEPCA_PROVISIONER_NAME: "cyberx",
    });
  });
});

/** Fake Durable Object context with a container and storage. */
function fakeCtx() {
  const store = new Map<string, unknown>();
  const container = {
    running: false,
    images: { base: "registry.cloudflare.com/acct/stepca@sha256:abc" },
    starts: [] as Array<{ env?: Record<string, string>; enableInternet?: boolean; instance?: unknown }>,
    labels: {} as Record<string, string>,
    destroyed: 0,
    start(o: { env?: Record<string, string>; enableInternet?: boolean; instance?: unknown; labels?: Record<string, string> }) {
      this.running = true; this.starts.push(o); this.labels = o.labels ?? {};
    },
    async inspect() { return this.running ? { image: "x", labels: this.labels } : null; },
    async destroy() { this.running = false; this.destroyed++; },
    async setInactivityTimeout() {},
    monitor() { return new Promise<void>(() => {}); },
    getTcpPort(port: number) {
      return { fetch: async (input: Request | string) => new Response(`port ${port} ${typeof input === "string" ? new URL(input).pathname : new URL(input.url).pathname}`) };
    },
  };
  const ctx = {
    container,
    storage: {
      get: async (k: string) => store.get(k),
      put: async (k: string, v: unknown) => { store.set(k, v); },
      deleteAll: async () => { store.clear(); },
    },
    blockConcurrencyWhile: async (fn: () => Promise<unknown>) => fn(),
  };
  return { ctx, container, store };
}

describe("StepCAContainer", () => {
  it("serves 404 until configured, then starts with pinned ports and no internet", async () => {
    const { ctx, container } = fakeCtx();
    const ca = new StepCAContainer(ctx as unknown as DurableObjectState, {} as never);
    expect((await ca.fetch(new Request("http://cyberx-stepca-a.cyberx.internal/health"))).status).toBe(404);
    expect(await ca.status()).toEqual({ configured: false, running: false });

    await ca.configure({ STEPCA_PROVISIONER_NAME: "cyberx" });
    const r = await ca.fetch(new Request("http://cyberx-stepca-a.cyberx.internal/1.0/sign"));
    expect(await r.text()).toBe("port 8080 /1.0/sign");
    expect(container.starts[0]).toMatchObject({
      instance: "lite", enableInternet: false,
      env: { STEPCA_PROVISIONER_NAME: "cyberx", PORT: "10000", STEPCA_PLAIN_PROXY_PORT: "8080" },
    });
    expect(await ca.status()).toEqual({ configured: true, running: true });
  });

  it("new CA material restarts a running container; remove forgets it", async () => {
    const { ctx, container, store } = fakeCtx();
    const ca = new StepCAContainer(ctx as unknown as DurableObjectState, {} as never);
    await ca.configure({ STEPCA_SIGNING_KEY_B64: "old" });
    await ca.fetch(new Request("http://x.cyberx.internal/health"));
    await ca.configure({ STEPCA_SIGNING_KEY_B64: "new" });
    expect(container.destroyed).toBe(1);
    await ca.fetch(new Request("http://x.cyberx.internal/health"));
    expect(container.starts[1]!.env!.STEPCA_SIGNING_KEY_B64).toBe("new");
    await ca.remove();
    expect(store.size).toBe(0);
    expect(container.running).toBe(false);
  });
});

describe("SidecarRouter: what answers for Gotenberg", () => {
  const convert = (env: Record<string, unknown>) => {
    const answers = (name: string) => ({ fetch: async (r: Request) => new Response(`${name} ${new URL(r.url).pathname}`) });
    const all = { GOTENBERG_CONTAINER: { getByName: () => answers("container") }, CONVERTER: answers("worker"), ...env };
    const router = new SidecarRouter({} as ExecutionContext, all as unknown as Env);
    return router.fetch(req("http://gotenberg.cyberx.internal/forms/libreoffice/convert", { method: "POST" })).then((r) => r.text());
  };

  it("the container, unless told otherwise", async () => {
    expect(await convert({})).toBe("container /forms/libreoffice/convert");
    expect(await convert({ PDF_CONVERTER: "container" })).toBe("container /forms/libreoffice/convert");
  });
  it('the converter Worker with PDF_CONVERTER="worker"', async () => {
    expect(await convert({ PDF_CONVERTER: "worker" })).toBe("worker /forms/libreoffice/convert");
  });
  it("an error if the binding is missing", async () => {
    await expect(async () => convert({ PDF_CONVERTER: "worker", CONVERTER: undefined })).rejects.toThrow(/no CONVERTER binding/);
  });
});
