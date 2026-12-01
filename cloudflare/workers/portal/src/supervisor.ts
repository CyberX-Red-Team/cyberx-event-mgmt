/**
 * Lifecycle of a container under the `durable_object` scheduling policy
 * (Durable Object Container API; @cloudflare/containers is deprecated).
 * Used by the portal, Gotenberg and step-ca containers; the defaults are the
 * portal's (port 8000, GET /health, always on).
 *
 * The platform no longer rolls out images, waits for ports or keeps the
 * container awake for us, so this class does it:
 *
 *  - ensureRunning(): start the container if needed, then wait until
 *    GET /health answers 200 before any request is forwarded.
 *  - reconcile(): if the running container was started from a different
 *    image (a new deploy) or with a different environment (a secret or var
 *    changed), destroy it and start a fresh one. Called when the Durable
 *    Object starts (deploys restart it) and on every keep-alive ping.
 *  - Inactivity: KEEP_AWAKE=true re-arms the maximum timeout (6 h) on every
 *    request/ping (the 1-minute cron keeps it armed => 24/7). KEEP_AWAKE=false
 *    lets the container stop after 30 idle minutes.
 *
 * Pure logic over a small ContainerLike interface so it can be unit-tested.
 */

export const PORT = 8000;
export const MAX_INACTIVITY_MS = 6 * 60 * 60 * 1000; // platform maximum
export const SLEEPY_INACTIVITY_MS = 30 * 60 * 1000;

export type InstanceSpec =
  | "lite" | "basic" | "standard-1" | "standard-2" | "standard-3" | "standard-4"
  | { vcpu: number; memoryMib: number; diskMb: number };

export interface ContainerLike {
  readonly running: boolean;
  start(options: {
    image: string;
    instance?: InstanceSpec;
    env?: Record<string, string>;
    enableInternet?: boolean;
    labels?: Record<string, string>;
  }): void;
  inspect(): Promise<{ image: string; labels: Record<string, string> } | null>;
  destroy(error?: unknown): Promise<void>;
  getTcpPort(port: number): { fetch(input: Request | string, init?: RequestInit): Promise<Response> };
  setInactivityTimeout(ms: number): Promise<void>;
  monitor(): Promise<void>;
}

export interface SupervisorOptions {
  image: string;
  instance: InstanceSpec;
  env: Record<string, string>;
  keepAwake: boolean;
  /** TCP port the app listens on (default 8000). */
  port?: number;
  /** Readiness path, must answer 2xx (default /health). */
  healthPath?: string;
  /** Idle timeout when keepAwake is false (default 30 min). */
  idleMs?: number;
  /** "app" label on the container (default cyberx-portal). */
  app?: string;
  /** Outbound internet for the container (default true; sidecars set false). */
  internet?: boolean;
  /** Runs before every start(), e.g. to register outbound intercepts (they reset on each start). */
  beforeStart?: () => Promise<void>;
  readinessTimeoutMs?: number;
  readinessIntervalMs?: number;
  sleep?: (ms: number) => Promise<void>;
  log?: (level: "info" | "warn" | "error", msg: string, fields?: Record<string, unknown>) => void;
}

/**
 * PORTAL_INSTANCE: a named type ("basic") or "custom:<vcpu>:<memoryMib>:<diskMb>",
 * e.g. "custom:0.25:512:2000". Platform minimums: 0.0625 vCPU, 256 MiB, 2000 MB.
 */
export function parseInstance(value: string | undefined): InstanceSpec {
  const v = (value ?? "basic").trim();
  const named = ["lite", "basic", "standard-1", "standard-2", "standard-3", "standard-4"];
  if (named.includes(v)) return v as InstanceSpec;
  const m = /^custom:([\d.]+):(\d+):(\d+)$/.exec(v);
  if (!m) throw new Error(`Invalid PORTAL_INSTANCE ${JSON.stringify(v)}`);
  const spec = { vcpu: Number(m[1]), memoryMib: Number(m[2]), diskMb: Number(m[3]) };
  if (spec.vcpu < 0.0625 || spec.memoryMib < 256 || spec.diskMb < 2000) {
    throw new Error(`PORTAL_INSTANCE below platform minimums (0.0625 vCPU, 256 MiB, 2000 MB): ${v}`);
  }
  return spec;
}

/**
 * Cloudflare connects to containers over plain HTTP only ("Connecting to a
 * container using HTTPS is not currently supported"; the hop is already
 * private), so incoming https:// requests are rewritten to http:// with the
 * same host, path and query. The edge Worker sends X-Forwarded-Proto: https,
 * which uvicorn (--proxy-headers) uses, so the app still sees HTTPS.
 */
export function toContainerRequest(request: Request): Request {
  const url = new URL(request.url);
  if (url.protocol === "http:") return request;
  url.protocol = "http:";
  // Build the request explicitly: passing the old Request as the init object
  // kept the https:// URL in workerd.
  const hasBody = request.method !== "GET" && request.method !== "HEAD";
  return new Request(url.toString(), {
    method: request.method,
    headers: request.headers,
    body: hasBody ? request.body : null,
    redirect: "manual",
    // Required by Node (tests) for streamed bodies; ignored by workerd.
    ...(hasBody ? { duplex: "half" } : {}),
  } as RequestInit);
}

/**
 * Container label holding the fingerprint. Cloudflare rejects label names
 * longer than 16 bytes ("Label names cannot exceed 16 bytes"), found on the
 * first real deploy; keep every label name short.
 */
export const FINGERPRINT_LABEL = "cx-fp";
export const APP_LABEL = "app";

/** Stable fingerprint of what the container was started with. */
export async function fingerprint(image: string, instance: InstanceSpec, env: Record<string, string>): Promise<string> {
  const sorted = Object.keys(env).sort().map((k) => [k, env[k]]);
  const data = new TextEncoder().encode(JSON.stringify({ image, instance, env: sorted }));
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", data));
  return Array.from(digest.slice(0, 12), (b) => b.toString(16).padStart(2, "0")).join("");
}

export class ContainerSupervisor {
  private readyPromise: Promise<void> | null = null;
  private readySettled = false;
  private fp: Promise<string>;
  private readonly sleep: (ms: number) => Promise<void>;
  private readonly log: NonNullable<SupervisorOptions["log"]>;

  private get port(): number {
    return this.opts.port ?? PORT;
  }

  /** True while the container process is running (it may still be starting up). */
  get running(): boolean {
    return this.container.running;
  }

  /** Stop the container now (it starts again on the next request). */
  async stop(reason = "stopped by request"): Promise<void> {
    this.readyPromise = null;
    if (this.container.running) await this.container.destroy(new Error(reason));
  }

  constructor(private readonly container: ContainerLike, private readonly opts: SupervisorOptions) {
    this.fp = fingerprint(opts.image, opts.instance, opts.env);
    this.sleep = opts.sleep ?? ((ms) => new Promise((r) => setTimeout(r, ms)));
    this.log = opts.log ?? ((level, msg, fields) => {
      const line = JSON.stringify({ level, msg, ...fields });
      if (level === "error") console.error(line); else console.log(line);
    });
  }

  /** Restart if the running container doesn't match the current image/env. */
  async reconcile(): Promise<"none" | "restarted"> {
    if (!this.container.running) return "none";
    const want = await this.fp;
    const info = await this.container.inspect();
    if (info && info.labels?.[FINGERPRINT_LABEL] === want) return "none";
    this.log("info", "portal container config changed; restarting", {
      running: info?.labels?.[FINGERPRINT_LABEL] ?? "unknown", want,
    });
    this.readyPromise = null;
    await this.container.destroy(new Error("configuration changed"));
    return "restarted";
  }

  /**
   * Start (if needed) and wait for /health. Concurrent callers share one
   * in-flight start; a completed start is reused only while the container is
   * still running (it may have slept or crashed since).
   */
  ensureRunning(): Promise<void> {
    if (this.readyPromise && (!this.readySettled || this.container.running)) return this.readyPromise;
    this.readySettled = false;
    const p = this.startAndWait().then(
      () => { if (this.readyPromise === p) this.readySettled = true; },
      (err) => {
        if (this.readyPromise === p) this.readyPromise = null;
        throw err;
      },
    );
    this.readyPromise = p;
    return p;
  }

  private async startAndWait(): Promise<void> {
    if (!this.container.running) {
      if (this.opts.beforeStart) await this.opts.beforeStart();
      this.container.start({
        image: this.opts.image,
        instance: this.opts.instance,
        env: this.opts.env,
        // Portal: SendGrid, Keycloak, OpenStack, DigitalOcean, R2, PlanetScale. Sidecars: none.
        enableInternet: this.opts.internet ?? true,
        labels: { [FINGERPRINT_LABEL]: await this.fp, [APP_LABEL]: this.opts.app ?? "cyberx-portal" },
      });
      this.log("info", "container starting", { app: this.opts.app ?? "cyberx-portal" });
      this.container.monitor().then(
        () => this.log("warn", "container exited", { app: this.opts.app ?? "cyberx-portal" }),
        (err) => this.log("error", "container crashed", { app: this.opts.app ?? "cyberx-portal", error: String(err) }),
      ).finally(() => { this.readyPromise = null; });
    }
    await this.armInactivity();
    const deadline = Date.now() + (this.opts.readinessTimeoutMs ?? 90_000);
    let lastError = "";
    while (Date.now() < deadline) {
      try {
        const r = await this.container.getTcpPort(this.port).fetch(`http://container.internal${this.opts.healthPath ?? "/health"}`);
        if (r.ok) return;
        lastError = `HTTP ${r.status}`;
      } catch (err) {
        lastError = String(err); // not listening yet
      }
      await this.sleep(this.opts.readinessIntervalMs ?? 1000);
    }
    throw new Error(`${this.opts.app ?? "cyberx-portal"} container not ready after ${this.opts.readinessTimeoutMs ?? 90_000} ms (${lastError})`);
  }

  armInactivity(): Promise<void> {
    return this.container.setInactivityTimeout(this.opts.keepAwake ? MAX_INACTIVITY_MS : (this.opts.idleMs ?? SLEEPY_INACTIVITY_MS));
  }

  async fetch(request: Request): Promise<Response> {
    await this.ensureRunning();
    await this.armInactivity();
    const forwarded = toContainerRequest(request);
    try {
      return await this.container.getTcpPort(this.port).fetch(forwarded);
    } catch (err) {
      this.log("error", "forward to container failed", { url: forwarded.url, error: String(err) });
      throw err;
    }
  }
}

/** Back-compat name used by the portal Worker and its tests. */
export const PortalSupervisor = ContainerSupervisor;
export type PortalSupervisor = ContainerSupervisor;
