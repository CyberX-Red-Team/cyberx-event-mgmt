/**
 * Portal Worker: hosts the FastAPI container (backend/Dockerfile) and does
 * nothing else. It is the ONLY Worker holding the app's secrets
 * (ENCRYPTION_KEY, SECRET_KEY, DATABASE_URL, ...), which it hands to the
 * container as environment variables. It has no public route; the edge,
 * cron and consumer Workers reach it through service bindings.
 *
 * Uses the `durable_object` scheduling policy and the Durable Object
 * Container API directly. Cloudflare deprecated the `default` policy and the
 * @cloudflare/containers package (Nov 2026), and the policy can't be changed
 * after an application is created. Lifecycle logic is in supervisor.ts.
 *
 * Exactly one instance ("portal"): the app keeps in-process state (one-shot
 * APScheduler jobs, rate-limit caches), so it must not be load-balanced yet.
 * Always on: a 1-minute cron pings it, re-arming the inactivity timeout and
 * restarting the container if it died or if a deploy changed its image/env.
 */
import { DurableObject } from "cloudflare:workers";
import { containerEnv, type ContainerEnvVars } from "./env";
import { parseInstance, PortalSupervisor, type ContainerLike } from "./supervisor";

export type Env = {
  PORTAL_CONTAINER: DurableObjectNamespace<PortalContainer>;
  /** "false" lets the container sleep after 30 idle minutes (cheaper staging). Default: always on. */
  KEEP_AWAKE?: string;
  /** Named instance type or "custom:<vcpu>:<memoryMib>:<diskMb>". Default "basic". */
  PORTAL_INSTANCE?: string;
} & ContainerEnvVars;

export class PortalContainer extends DurableObject<Env> {
  private supervisor: PortalSupervisor;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    const container = ctx.container as unknown as ContainerLike & { images: Record<string, string> };
    this.supervisor = new PortalSupervisor(container, {
      image: container.images.base!,
      instance: parseInstance(env.PORTAL_INSTANCE),
      env: containerEnv(env as unknown as Record<string, unknown>),
      keepAwake: env.KEEP_AWAKE !== "false",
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
