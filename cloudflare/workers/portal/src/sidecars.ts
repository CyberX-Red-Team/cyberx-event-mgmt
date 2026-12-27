/**
 * Gotenberg and step-ca as on-demand containers, reached by the portal
 * container through outbound interception (never over the public internet).
 *
 * The portal Durable Object registers `*.cyberx.internal` with
 * ctx.container.interceptOutboundHttp() before each start; every request the
 * portal app makes to such a host runs SidecarRouter (index.ts), which calls
 * routeSidecarRequest() below:
 *
 *   http://gotenberg.cyberx.internal/...           -> Gotenberg container (one instance), or the
 *                                                     converter Worker with PDF_CONVERTER="worker"
 *   http://cyberx-stepca-<x>.cyberx.internal/...   -> that CA chain's step-ca container
 *   http://sidecars.cyberx.internal/...            -> control API (CloudflareSidecarManager)
 *     POST   /stepca/<name>         {"env": {...}}  store CA config, returns {id, url}
 *     GET    /stepca/<name>/status                 {configured, running}
 *     POST   /stepca/<name>/stop                    stop now (it restarts on next use)
 *     DELETE /stepca/<name>                          stop and forget the config
 *
 * Containers start on first use and stop after an idle period. Only the
 * portal container can reach any of this; there is no public route.
 */

export const SIDECAR_SUFFIX = ".cyberx.internal";
export const CONTROL_HOST = `sidecars${SIDECAR_SUFFIX}`;
export const GOTENBERG_HOST = `gotenberg${SIDECAR_SUFFIX}`;

/** Matches the Render-era service names: cyberx-stepca-<slug> (DNS label <= 63). */
export const STEPCA_NAME = /^cyberx-stepca-[a-z0-9](?:[a-z0-9-]{0,47}[a-z0-9])?$/;

export interface StepCAControl {
  configure(env: Record<string, string>): Promise<void>;
  status(): Promise<{ configured: boolean; running: boolean }>;
  stop(): Promise<void>;
  remove(): Promise<void>;
  fetch(request: Request): Promise<Response>;
}

export interface SidecarDeps {
  gotenberg(): { fetch(request: Request): Promise<Response> };
  stepca(name: string): StepCAControl;
}

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

function validEnv(v: unknown): v is Record<string, string> {
  return !!v && typeof v === "object" && !Array.isArray(v) &&
    Object.entries(v as Record<string, unknown>).every(([k, val]) => /^[A-Z][A-Z0-9_]{0,63}$/.test(k) && typeof val === "string");
}

export async function routeSidecarRequest(request: Request, deps: SidecarDeps): Promise<Response> {
  const url = new URL(request.url);
  const host = url.hostname.toLowerCase();

  if (host === GOTENBERG_HOST) return deps.gotenberg().fetch(request);

  if (host.endsWith(SIDECAR_SUFFIX) && host !== CONTROL_HOST) {
    const name = host.slice(0, -SIDECAR_SUFFIX.length);
    if (!STEPCA_NAME.test(name)) return json(404, { detail: "Unknown sidecar" });
    return deps.stepca(name).fetch(request);
  }

  if (host !== CONTROL_HOST) return json(404, { detail: "Unknown sidecar" });

  const m = /^\/stepca\/([^/]+)(\/status|\/stop)?$/.exec(url.pathname);
  if (!m || !STEPCA_NAME.test(m[1]!)) return json(404, { detail: "Not found" });
  const name = m[1]!;
  const action = m[2] ?? "";
  const ca = deps.stepca(name);

  if (action === "" && request.method === "POST") {
    let body: unknown;
    try {
      body = await request.json();
    } catch {
      return json(400, { detail: "Invalid JSON" });
    }
    const env = (body as { env?: unknown })?.env;
    if (!validEnv(env)) return json(400, { detail: "env must be an object of UPPER_CASE string values" });
    await ca.configure(env);
    return json(200, { id: name, url: `http://${name}${SIDECAR_SUFFIX}` });
  }
  if (action === "" && request.method === "DELETE") {
    await ca.remove();
    return json(200, { id: name, deleted: true });
  }
  if (action === "/status" && request.method === "GET") return json(200, { id: name, ...(await ca.status()) });
  if (action === "/stop" && request.method === "POST") {
    await ca.stop();
    return json(200, { id: name, stopped: true });
  }
  return json(405, { detail: "Method not allowed" });
}

/**
 * Environment for a step-ca container. Fixed values override anything stored:
 * PORT=10000 so the app's JWT audience (https://localhost:10000/1.0/sign,
 * derived from a portless URL) matches what step-ca listens on, and the plain
 * HTTP relay on 8080 is what the Worker connects to (step-ca speaks HTTPS only).
 */
export const STEPCA_PORT = 10000;
export const STEPCA_RELAY_PORT = 8080;
export function stepcaContainerEnv(stored: Record<string, string>): Record<string, string> {
  return { ...stored, PORT: String(STEPCA_PORT), STEPCA_PLAIN_PROXY_PORT: String(STEPCA_RELAY_PORT) };
}
