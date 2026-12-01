import { describe, expect, it } from "vitest";
import { containerEnv } from "./env";
import {
  fingerprint,
  MAX_INACTIVITY_MS,
  parseInstance,
  PortalSupervisor,
  SLEEPY_INACTIVITY_MS,
  type ContainerLike,
  type InstanceSpec,
} from "./supervisor";

/** Fake container: becomes healthy after `bootPolls` health checks. */
class FakeContainer implements ContainerLike {
  running = false;
  starts: Array<Parameters<ContainerLike["start"]>[0]> = [];
  destroyed = 0;
  timeouts: number[] = [];
  forwarded: string[] = [];
  healthPolls = 0;
  labels: Record<string, string> = {};
  constructor(public bootPolls = 2, public neverHealthy = false) {}

  start(options: Parameters<ContainerLike["start"]>[0]) {
    this.running = true;
    this.starts.push(options);
    this.labels = options.labels ?? {};
    this.healthPolls = 0;
  }
  async inspect() { return this.running ? { image: "img", labels: this.labels } : null; }
  async destroy() { this.running = false; this.destroyed++; }
  async setInactivityTimeout(ms: number) { this.timeouts.push(ms); }
  monitor() { return new Promise<void>(() => {}); }
  getTcpPort() {
    return {
      fetch: async (input: Request | string) => {
        const url = typeof input === "string" ? input : input.url;
        if (new URL(url).pathname === "/health") {
          this.healthPolls++;
          if (this.neverHealthy || this.healthPolls <= this.bootPolls) throw new Error("connection refused");
          return new Response("{}", { status: 200 });
        }
        this.forwarded.push(url);
        return new Response("app", { status: 200 });
      },
    };
  }
}

const base = (c: FakeContainer, over: Partial<ConstructorParameters<typeof PortalSupervisor>[1]> = {}) =>
  new PortalSupervisor(c, {
    image: "registry.cloudflare.com/acct/portal@sha256:aaa",
    instance: "basic",
    env: { SECRET_KEY: "s" },
    keepAwake: true,
    sleep: async () => {},
    log: () => {},
    ...over,
  });

describe("parseInstance", () => {
  it("accepts named and custom sizes", () => {
    expect(parseInstance(undefined)).toBe("basic");
    expect(parseInstance("standard-1")).toBe("standard-1");
    expect(parseInstance("custom:0.25:512:2000")).toEqual({ vcpu: 0.25, memoryMib: 512, diskMb: 2000 });
  });
  it("rejects junk and sizes under the platform minimums", () => {
    expect(() => parseInstance("huge")).toThrow();
    expect(() => parseInstance("custom:0.01:512:2000")).toThrow(/minimums/);
    expect(() => parseInstance("custom:0.25:128:2000")).toThrow(/minimums/);
    expect(() => parseInstance("custom:0.25:512:1000")).toThrow(/minimums/);
  });
});

describe("PortalSupervisor", () => {
  it("starts once, waits for /health, then forwards", async () => {
    const c = new FakeContainer(3);
    const s = base(c);
    const resp = await s.fetch(new Request("https://events.example/dashboard"));
    expect(await resp.text()).toBe("app");
    expect(c.starts).toHaveLength(1);
    expect(c.starts[0]).toMatchObject({ instance: "basic", enableInternet: true, env: { SECRET_KEY: "s" } });
    expect(c.healthPolls).toBe(4);
    await s.fetch(new Request("https://events.example/other"));
    expect(c.starts).toHaveLength(1); // no restart
    expect(c.forwarded).toHaveLength(2);
  });

  it("concurrent first requests share one start", async () => {
    const c = new FakeContainer(2);
    const s = base(c);
    await Promise.all([1, 2, 3].map((i) => s.fetch(new Request(`https://e/${i}`))));
    expect(c.starts).toHaveLength(1);
  });

  it("starts again after the container stopped (slept or crashed)", async () => {
    const c = new FakeContainer(0);
    const s = base(c);
    await s.fetch(new Request("https://e/"));
    c.running = false; // inactivity timeout or crash
    await s.fetch(new Request("https://e/"));
    expect(c.starts).toHaveLength(2);
  });

  it("fails clearly when the app never becomes healthy, and retries next time", async () => {
    const c = new FakeContainer(0, true);
    let t = 0;
    const s = base(c, { readinessTimeoutMs: 5, readinessIntervalMs: 1, sleep: async () => { t++; await new Promise((r) => setTimeout(r, 2)); } });
    await expect(s.fetch(new Request("https://e/"))).rejects.toThrow(/not ready/);
    c.neverHealthy = false;
    await expect(s.fetch(new Request("https://e/"))).resolves.toBeInstanceOf(Response);
    expect(t).toBeGreaterThan(0);
  });

  it("keeps the container awake (6 h timeout) or lets it sleep (30 min)", async () => {
    const awake = new FakeContainer(0);
    await base(awake).fetch(new Request("https://e/"));
    expect(new Set(awake.timeouts)).toEqual(new Set([MAX_INACTIVITY_MS]));
    const sleepy = new FakeContainer(0);
    await base(sleepy, { keepAwake: false }).fetch(new Request("https://e/"));
    expect(new Set(sleepy.timeouts)).toEqual(new Set([SLEEPY_INACTIVITY_MS]));
  });

  it("restarts after a deploy changes the image or env, not otherwise", async () => {
    const c = new FakeContainer(0);
    await base(c).fetch(new Request("https://e/"));
    // Same config (e.g. the Durable Object restarted for an unrelated reason): keep running.
    expect(await base(c).reconcile()).toBe("none");
    // New image digest after a deploy.
    const newImage = base(c, { image: "registry.cloudflare.com/acct/portal@sha256:bbb" });
    expect(await newImage.reconcile()).toBe("restarted");
    expect(c.destroyed).toBe(1);
    await newImage.fetch(new Request("https://e/"));
    expect(c.starts).toHaveLength(2);
    // A rotated secret.
    expect(await base(c, { image: "registry.cloudflare.com/acct/portal@sha256:bbb", env: { SECRET_KEY: "rotated" } }).reconcile()).toBe("restarted");
  });

  it("reconcile is a no-op when nothing is running", async () => {
    expect(await base(new FakeContainer()).reconcile()).toBe("none");
  });
});

describe("fingerprint and env", () => {
  it("is order-independent and changes with any input", async () => {
    const i: InstanceSpec = "basic";
    expect(await fingerprint("a", i, { X: "1", Y: "2" })).toBe(await fingerprint("a", i, { Y: "2", X: "1" }));
    expect(await fingerprint("a", i, { X: "1" })).not.toBe(await fingerprint("b", i, { X: "1" }));
    expect(await fingerprint("a", i, { X: "1" })).not.toBe(await fingerprint("a", "lite", { X: "1" }));
  });

  it("passes only listed, non-empty variables to the container", () => {
    const env = containerEnv({ SECRET_KEY: "s", DATABASE_URL: "", NOT_LISTED: "x", PORTAL_CONTAINER: {}, GIT_COMMIT: "abc" });
    expect(env).toEqual({ SECRET_KEY: "s", GIT_COMMIT: "abc" });
  });
});

describe("container labels (Cloudflare: names <= 16 bytes)", () => {
  it("every label the supervisor sets has a short enough name", async () => {
    const c = new FakeContainer(0);
    await base(c, { app: "cyberx-stepca" }).fetch(new Request("https://e/"));
    const names = Object.keys(c.starts[0]!.labels ?? {});
    expect(names.length).toBeGreaterThan(0);
    for (const n of names) expect(new TextEncoder().encode(n).length).toBeLessThanOrEqual(16);
  });
});

describe("requests to the container (Cloudflare: plain HTTP only)", () => {
  it("rewrites https to http, keeping host, path, query, method, headers and body", async () => {
    const { toContainerRequest } = await import("./supervisor");
    const r = toContainerRequest(new Request("https://events.example.org/api/x?y=1", {
      method: "POST", headers: { "X-Forwarded-Proto": "https", Cookie: "a=b" }, body: "payload",
    }));
    expect(r.url).toBe("http://events.example.org/api/x?y=1");
    expect(r.method).toBe("POST");
    expect(r.headers.get("X-Forwarded-Proto")).toBe("https");
    expect(r.headers.get("Cookie")).toBe("a=b");
    expect(await r.text()).toBe("payload");
  });

  it("the supervisor forwards http:// URLs to the container", async () => {
    const c = new FakeContainer(0);
    await base(c).fetch(new Request("https://events.example.org/dashboard"));
    expect(c.forwarded).toEqual(["http://events.example.org/dashboard"]);
  });
});
