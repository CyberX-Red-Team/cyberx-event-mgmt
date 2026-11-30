import { describe, expect, it } from "vitest";

/**
 * workerd treats every named export of a Worker's main module as an
 * entrypoint and refuses to start if one isn't a handler or class (found by
 * the Phase 1 end-to-end test: `MAX_KEYCLOAK_BODY` broke the webhooks Worker).
 * Keep entry modules to the default handler plus Durable Object classes.
 */
const ENTRIES: Record<string, { load: () => Promise<Record<string, unknown>>; classes: string[] }> = {
  webhooks: { load: () => import("./webhooks/src/index"), classes: [] },
  "queue-consumer": { load: () => import("./queue-consumer/src/index"), classes: [] },
  cron: { load: () => import("./cron/src/index"), classes: ["JobLock"] },
  edge: { load: () => import("./edge/src/index"), classes: [] },
  portal: { load: () => import("./portal/src/index"), classes: ["GotenbergContainer", "PortalContainer", "SidecarRouter", "StepCAContainer"] },
};

describe("Worker entry modules export only handlers", () => {
  for (const [name, { load, classes }] of Object.entries(ENTRIES)) {
    it(name, async () => {
      const mod = await load();
      expect(Object.keys(mod).sort()).toEqual(["default", ...classes].sort());
      for (const c of classes) expect(typeof mod[c]).toBe("function");
      expect(typeof mod.default).toBe("object");
    });
  }
});
