/**
 * Portal Worker: hosts the FastAPI container (backend/Dockerfile) plus its
 * on-demand sidecars (Gotenberg, step-ca). It is the ONLY Worker holding the
 * app's secrets (ENCRYPTION_KEY, SECRET_KEY, DATABASE_URL, ...), which it
 * hands to the portal container as environment variables. It has no public
 * route; the edge, cron and consumer Workers reach it through service
 * bindings (from Phase 3 cutover).
 *
 * Uses the `durable_object` scheduling policy and the Durable Object
 * Container API directly. Cloudflare deprecated the `default` policy and the
 * @cloudflare/containers package (Nov 2026), and the policy can't be changed
 * after an application is created. Lifecycle logic is in supervisor.ts, the
 * sidecar routing in sidecars.ts.
 *
 * Exactly one portal instance ("portal"): the app keeps in-process state
 * (one-shot APScheduler jobs, rate-limit caches), so it must not be
 * load-balanced yet. Always on: a 1-minute cron pings it, re-arming the
 * inactivity timeout and restarting the container if it died or if a deploy
 * changed its image/env.
 *
 * Entry module rule: export only the default handler, Durable Object classes
 * and WorkerEntrypoint classes (workerd rejects other named exports).
 */
import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";
import { containerEnv, type ContainerEnvVars } from "./env";
import {
  routeSidecarRequest,
  STEPCA_RELAY_PORT,
  stepcaContainerEnv,
  type StepCAControl,
} from "./sidecars";
import { ContainerSupervisor, parseInstance, type ContainerLike } from "./supervisor";

export type Env = {
  PORTAL_CONTAINER: DurableObjectNamespace<PortalContainer>;
  GOTENBERG_CONTAINER: DurableObjectNamespace<GotenbergContainer>;
  STEPCA_CONTAINER: DurableObjectNamespace<StepCAContainer>;
  /** "false" lets the portal sleep after 30 idle minutes (cheaper staging). Default: always on. */
  KEEP_AWAKE?: string;
  /** Named instance type or "custom:<vcpu>:<memoryMib>:<diskMb>". Defaults: portal basic, gotenberg basic, step-ca lite. */
  PORTAL_INSTANCE?: string;
  GOTENBERG_INSTANCE?: string;
  STEPCA_INSTANCE?: string;
  /** What answers at gotenberg.cyberx.internal: "worker" (the CONVERTER binding) or "container" (Gotenberg, the default). */
  PDF_CONVERTER?: string;
  /** A Worker without a public address that takes Gotenberg's requests and needs no cold start. */
  CONVERTER?: Fetcher;
} & ContainerEnvVars;

type ContainerWithImages = ContainerLike & {
  images: Record<string, string>;
  interceptOutboundHttp(addr: string, binding: unknown): Promise<void>;
};

export class PortalContainer extends DurableObject<Env> {
  private supervisor: ContainerSupervisor;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    const container = ctx.container as unknown as ContainerWithImages;
    const exports = (ctx as unknown as { exports: { SidecarRouter: unknown } }).exports;
    this.supervisor = new ContainerSupervisor(container, {
      image: container.images.base!,
      instance: parseInstance(env.PORTAL_INSTANCE),
      env: containerEnv(env as unknown as Record<string, unknown>),
      keepAwake: env.KEEP_AWAKE !== "false",
      // Intercepts reset whenever the container starts, so register them each time.
      beforeStart: () => container.interceptOutboundHttp("*.cyberx.internal", exports.SidecarRouter),
    });
    // A deploy restarts the Durable Object: pick up a new image/env before serving.
    void ctx.blockConcurrencyWhile(async () => {
      await this.supervisor.reconcile();
    });
  }

  override async fetch(request: Request): Promise<Response> {
    return this.supervisor.fetch(request);
  }

  /** Keep-alive from the cron trigger: reconcile, (re)start, re-arm the timeout. */
  async ping(): Promise<{ restarted: boolean }> {
    const r = await this.supervisor.reconcile();
    await this.supervisor.ensureRunning();
    return { restarted: r === "restarted" };
  }
}

/** Gotenberg (DOCX -> PDF for CPE certificates): one instance, sleeps after 10 idle minutes. */
export class GotenbergContainer extends DurableObject<Env> {
  private supervisor: ContainerSupervisor;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    const container = ctx.container as unknown as ContainerWithImages;
    this.supervisor = new ContainerSupervisor(container, {
      image: container.images.base!,
      instance: parseInstance(env.GOTENBERG_INSTANCE ?? "basic"),
      env: {},
      keepAwake: false,
      idleMs: 10 * 60 * 1000,
      port: 3000,
      healthPath: "/health",
      app: "cyberx-gotenberg",
      internet: false,
      readinessTimeoutMs: 180_000, // LibreOffice cold start
    });
    void ctx.blockConcurrencyWhile(async () => {
      await this.supervisor.reconcile();
    });
  }

  override async fetch(request: Request): Promise<Response> {
    return this.supervisor.fetch(request);
  }
}

/**
 * One step-ca per CA chain (Durable Object named after the chain's service
 * name). Its CA material arrives through the control API and is kept in this
 * Durable Object's storage (encrypted at rest), as Render kept it in service
 * env vars. Sleeps after 30 idle minutes; restarts on next use.
 */
export class StepCAContainer extends DurableObject<Env> implements StepCAControl {
  private sup: ContainerSupervisor | null = null;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    void ctx.blockConcurrencyWhile(async () => {
      await (await this.supervisor())?.reconcile();
    });
  }

  private async supervisor(): Promise<ContainerSupervisor | null> {
    if (this.sup) return this.sup;
    const stored = await this.ctx.storage.get<Record<string, string>>("env");
    if (!stored) return null;
    const container = this.ctx.container as unknown as ContainerWithImages;
    this.sup = new ContainerSupervisor(container, {
      image: container.images.base!,
      instance: parseInstance(this.env.STEPCA_INSTANCE ?? "lite"),
      env: stepcaContainerEnv(stored),
      keepAwake: false,
      idleMs: 30 * 60 * 1000,
      port: STEPCA_RELAY_PORT,
      healthPath: "/health",
      app: "cyberx-stepca",
      internet: false,
      readinessTimeoutMs: 120_000,
    });
    return this.sup;
  }

  async configure(env: Record<string, string>): Promise<void> {
    await this.ctx.storage.put("env", env);
    this.sup = null;
    // Running with old CA material? reconcile() sees the new fingerprint and stops it.
    await (await this.supervisor())?.reconcile();
  }

  async status(): Promise<{ configured: boolean; running: boolean }> {
    const configured = (await this.ctx.storage.get("env")) !== undefined;
    return { configured, running: this.ctx.container?.running ?? false };
  }

  async stop(): Promise<void> {
    const sup = await this.supervisor();
    if (sup) await sup.stop();
    else if (this.ctx.container?.running) await this.ctx.container.destroy(new Error("stopped by request"));
  }

  async remove(): Promise<void> {
    await this.stop();
    await this.ctx.storage.deleteAll();
    this.sup = null;
  }

  override async fetch(request: Request): Promise<Response> {
    const sup = await this.supervisor();
    if (!sup) {
      return new Response(JSON.stringify({ detail: "step-ca not configured" }), {
        status: 404, headers: { "Content-Type": "application/json" },
      });
    }
    return sup.fetch(request);
  }
}

/** Outbound handler for the portal container's *.cyberx.internal requests. */
export class SidecarRouter extends WorkerEntrypoint<Env> {
  override fetch(request: Request): Promise<Response> {
    return routeSidecarRequest(request, {
      gotenberg: () => {
        if (this.env.PDF_CONVERTER !== "worker") return this.env.GOTENBERG_CONTAINER.getByName("gotenberg");
        if (!this.env.CONVERTER) throw new Error('PDF_CONVERTER is "worker", but there is no CONVERTER binding');
        return this.env.CONVERTER;
      },
      stepca: (name) => this.env.STEPCA_CONTAINER.getByName(name) as unknown as StepCAControl,
    });
  }
}

const portal = (env: Env) => env.PORTAL_CONTAINER.getByName("portal");

export default {
  fetch: (request, env) => portal(env).fetch(request),

  async scheduled(_controller, env, ctx) {
    if (env.KEEP_AWAKE === "false") return; // pings would keep a sleeping container awake
    ctx.waitUntil(
      portal(env)
        .ping()
        .then((r) => {
          if (r.restarted) console.log(JSON.stringify({ level: "info", msg: "portal container restarted by keep-alive" }));
        })
        .catch((e) => console.error(JSON.stringify({ level: "error", msg: "portal keep-alive failed", error: String(e) }))),
    );
  },
} satisfies ExportedHandler<Env>;
