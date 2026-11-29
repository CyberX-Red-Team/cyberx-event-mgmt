import { describe, expect, it } from "vitest";
import { LeaseLock, type Lease, type LeaseStorage } from "./lock";
import { runDue, runJob, type Env } from "./handler";
import { dueJobs, SCHEDULE } from "./schedule";

class MemStorage implements LeaseStorage {
  m = new Map<string, Lease>();
  async get(k: string) { return this.m.get(k); }
  async put(k: string, v: Lease) { this.m.set(k, v); }
  async delete(k: string) { return this.m.delete(k); }
}

/** DurableObjectNamespace stand-in: one LeaseLock per job name. */
function lockNamespace(now: () => number = Date.now) {
  const locks = new Map<string, LeaseLock>();
  return {
    locks,
    idFromName: (name: string) => name,
    get: (id: string) => {
      if (!locks.has(id)) locks.set(id, new LeaseLock(new MemStorage(), now));
      return locks.get(id)!;
    },
  };
}

function portal(status = 200, calls: string[] = [], delayMs = 0, body = "{}"): Fetcher {
  return {
    fetch: async (req: Request) => {
      calls.push(`${new URL(req.url).pathname}${new URL(req.url).search}|${req.headers.get("X-Internal-Auth")}`);
      if (delayMs) await new Promise((r) => setTimeout(r, delayMs));
      return new Response(body, { status });
    },
  } as unknown as Fetcher;
}

const at = (iso: string) => new Date(iso);

describe("schedule", () => {
  it("every-minute jobs run every minute; 30s jobs use two passes", () => {
    const names = dueJobs(at("2026-12-01T10:01:00Z")).map((j) => j.job);
    expect(names).toEqual(expect.arrayContaining(["license_slot_reaper", "instance_status_sync", "vpn_import", "vpn_delete"]));
    expect(SCHEDULE.find((j) => j.job === "vpn_import")!.passes).toBe(2);
  });

  it("interval offsets spread load", () => {
    expect(dueJobs(at("2026-12-01T10:00:00Z")).map((j) => j.job)).toContain("email_batch_processor");
    expect(dueJobs(at("2026-12-01T10:07:00Z")).map((j) => j.job)).toContain("session_cleanup");
    expect(dueJobs(at("2026-12-01T10:00:00Z")).map((j) => j.job)).not.toContain("session_cleanup");
    expect(dueJobs(at("2026-12-01T10:03:00Z")).map((j) => j.job)).toContain("email_discovery");
    expect(dueJobs(at("2026-12-01T11:03:00Z")).map((j) => j.job)).not.toContain("email_discovery");
  });

  it("reminders run at a fixed daytime hour, overridable", () => {
    expect(dueJobs(at("2026-12-01T15:00:00Z")).map((j) => j.job)).toContain("invitation_reminders");
    expect(dueJobs(at("2026-12-01T00:00:00Z")).map((j) => j.job)).not.toContain("invitation_reminders");
    expect(dueJobs(at("2026-12-01T14:00:00Z"), { reminderHourUtc: 14 }).map((j) => j.job)).toContain("invitation_reminders");
  });

  it("daily jobs run once a day", () => {
    let count = 0;
    for (let m = 0; m < 1440; m++) {
      const d = new Date(Date.UTC(2026, 11, 1, 0, m));
      if (dueJobs(d).some((j) => j.job === "data_retention")) count++;
    }
    expect(count).toBe(1);
  });

  it("PAUSE_EVENT_JOBS skips event-only jobs; DISABLED_JOBS skips named jobs", () => {
    const paused = dueJobs(at("2026-12-01T10:00:00Z"), { pauseEventJobs: true }).map((j) => j.job);
    expect(paused).not.toContain("license_slot_reaper");
    expect(paused).toContain("vpn_import");
    const disabled = dueJobs(at("2026-12-01T10:00:00Z"), { disabled: new Set(["vpn_import"]) }).map((j) => j.job);
    expect(disabled).not.toContain("vpn_import");
  });

  it("every job is reachable at least once a day", () => {
    const seen = new Set<string>();
    for (let m = 0; m < 1440; m++) dueJobs(new Date(Date.UTC(2026, 11, 1, 0, m))).forEach((j) => seen.add(j.job));
    expect([...seen].sort()).toEqual(SCHEDULE.map((j) => j.job).sort());
  });
});

describe("LeaseLock", () => {
  it("blocks a second holder until release or expiry", async () => {
    let now = 1000;
    const lock = new LeaseLock(new MemStorage(), () => now);
    expect((await lock.acquire("a", 100)).acquired).toBe(true);
    expect((await lock.acquire("b", 100)).acquired).toBe(false);
    now = 1101; // expired
    expect((await lock.acquire("b", 100)).acquired).toBe(true);
    expect(await lock.release("a")).toBe(false); // not the holder any more
    expect(await lock.release("b")).toBe(true);
    expect((await lock.acquire("c", 100)).acquired).toBe(true);
  });
});

describe("runJob / runDue", () => {
  const job = SCHEDULE.find((j) => j.job === "vpn_import")!;

  it("calls the portal with secret and pass parameters, then releases", async () => {
    const calls: string[] = [];
    const ns = lockNamespace();
    const env = { JOB_LOCK: ns, PORTAL: portal(200, calls), INTERNAL_API_SECRET: "k" } as unknown as Env;
    expect(await runJob(job, env, "h1")).toBe("ok");
    expect(calls).toEqual(["/api/internal/jobs/vpn_import?passes=2&pass_interval=30|k"]);
    expect((await ns.get("vpn_import").acquire("h2", 1000)).acquired).toBe(true);
  });

  it("skips while another run holds the lease (no overlap)", async () => {
    const ns = lockNamespace();
    await ns.get("vpn_import").acquire("previous-minute", 60_000);
    const calls: string[] = [];
    const env = { JOB_LOCK: ns, PORTAL: portal(200, calls), INTERNAL_API_SECRET: "k" } as unknown as Env;
    expect(await runJob(job, env, "h1")).toBe("skipped-locked");
    expect(calls).toHaveLength(0);
  });

  it("reports failures and 409s, and still releases the lease", async () => {
    const ns = lockNamespace();
    const failEnv = { JOB_LOCK: ns, PORTAL: portal(500), INTERNAL_API_SECRET: "k" } as unknown as Env;
    expect(await runJob(job, failEnv, "h1")).toBe("failed");
    const busyEnv = { JOB_LOCK: ns, PORTAL: portal(409), INTERNAL_API_SECRET: "k" } as unknown as Env;
    expect(await runJob(job, busyEnv, "h2")).toBe("skipped-busy");
    expect((await ns.get("vpn_import").acquire("h3", 1000)).acquired).toBe(true);
  });

  it("does nothing unless SCHEDULER_ENABLED=true", async () => {
    const calls: string[] = [];
    const env = { JOB_LOCK: lockNamespace(), PORTAL: portal(200, calls), INTERNAL_API_SECRET: "k" } as unknown as Env;
    expect(await runDue(at("2026-12-01T10:00:00Z"), env)).toEqual({});
    expect(calls).toHaveLength(0);
    const on = { ...env, SCHEDULER_ENABLED: "true" } as Env;
    const results = await runDue(at("2026-12-01T10:00:00Z"), on);
    expect(Object.values(results).every((r) => r === "ok")).toBe(true);
    expect(calls.length).toBe(Object.keys(results).length);
  });
});

describe("review fixes", () => {
  it("a duplicate delivery of the same tick is skipped, not re-run (finding 5)", async () => {
    const calls: string[] = [];
    const ns = lockNamespace();
    const env = {
      JOB_LOCK: ns, PORTAL: portal(200, calls, 30), INTERNAL_API_SECRET: "k", SCHEDULER_ENABLED: "true",
      DISABLED_JOBS: SCHEDULE.filter((j) => j.job !== "data_retention").map((j) => j.job).join(","),
    } as unknown as Env;
    const tick = at("2026-12-01T03:30:00Z");
    const [a, b] = await Promise.all([runDue(tick, env), runDue(tick, env)]);
    expect([a.data_retention, b.data_retention].sort()).toEqual(["ok", "skipped-locked"]);
    expect(calls).toHaveLength(1);
  });

  it("reports jobs that finished with logged errors", async () => {
    const env = {
      JOB_LOCK: lockNamespace(), INTERNAL_API_SECRET: "k",
      PORTAL: portal(200, [], 0, JSON.stringify({ status: "errors", errors: 2, error_loggers: ["app.tasks.x"] })),
    } as unknown as Env;
    expect(await runJob(SCHEDULE.find((j) => j.job === "vpn_import")!, env, "h")).toBe("errors");
  });
});
