/**
 * Portal Worker: hosts the FastAPI container (backend/Dockerfile) and does
 * nothing else. It is the ONLY Worker holding the app's secrets
 * (ENCRYPTION_KEY, SECRET_KEY, DATABASE_URL, ...), which it hands to the
 * container as environment variables. It has no public route; the edge,
 * cron and consumer Workers reach it through service bindings.
 *
 * Always on: onActivityExpired() is overridden so the container is never
 * put to sleep, and a 1-minute cron pings /health so a crashed container is
 * restarted promptly even with no traffic. Exactly one instance ("portal"):
 * the app keeps in-process state (one-shot APScheduler jobs, rate-limit
 * caches), so it must not be load-balanced across instances yet.
 *
 * Phase 3 (not here yet): Gotenberg and step-ca Container classes that
 * sleep when idle, driven by CloudflareSidecarManager in the app.
 */
import { Container, getContainer } from "@cloudflare/containers";
import { containerEnv, type ContainerEnvVars } from "./env";

export type Env = { PORTAL_CONTAINER: DurableObjectNamespace<PortalContainer> } & ContainerEnvVars;

export class PortalContainer extends Container<Env> {
  override defaultPort = 8000;
  // Irrelevant while onActivityExpired never stops it; kept long as a backstop.
  override sleepAfter = "24h";
  override enableInternet = true; // SendGrid, Keycloak, OpenStack, DigitalOcean, R2, PlanetScale

  constructor(ctx: ConstructorParameters<typeof Container<Env>>[0], env: Env) {
    super(ctx, env);
    this.envVars = containerEnv(env as unknown as Record<string, unknown>);
  }

  override async onActivityExpired(): Promise<void> {
    // 24/7: never put the portal to sleep.
  }

  override onStart(): void {
    console.log(JSON.stringify({ level: "info", msg: "portal container started" }));
  }

  override onStop(params: { exitCode?: number; reason?: string }): void {
    console.error(JSON.stringify({ level: "error", msg: "portal container stopped", ...params }));
  }

  override onError(error: unknown): unknown {
    console.error(JSON.stringify({ level: "error", msg: "portal container error", error: String(error) }));
    throw error;
  }
}

const portal = (env: Env) => getContainer(env.PORTAL_CONTAINER, "portal");

export default {
  fetch: (request, env) => portal(env).fetch(request),

  // Keep-alive / auto-restart: starts the container if it isn't running.
  async scheduled(_controller, env, ctx) {
    ctx.waitUntil(
      portal(env)
        .fetch(new Request("http://portal.internal/health"))
        .then((r) => {
          if (!r.ok) console.warn(JSON.stringify({ level: "warn", msg: "portal health check failed", status: r.status }));
        })
        .catch((e) => console.error(JSON.stringify({ level: "error", msg: "portal health check error", error: String(e) }))),
    );
  },
} satisfies ExportedHandler<Env>;
