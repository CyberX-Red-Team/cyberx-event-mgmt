/**
 * Cron Worker: replaces APScheduler when the portal runs with
 * SCHEDULER_MODE=external.
 *
 * Every minute: work out which jobs are due (schedule.ts), take each job's
 * Durable Object lease lock, call POST /api/internal/jobs/{name} on the
 * portal with the shared secret, release the lock. A job still running from
 * a previous minute keeps its lease, so the new run is skipped (no overlap).
 *
 * Vars: PAUSE_EVENT_JOBS ("true" between events), REMINDER_HOUR_UTC,
 *       DISABLED_JOBS (comma list), SCHEDULER_ENABLED ("false" = do nothing;
 *       the safe default until the portal is switched to external mode).
 */
import { log, portalRequest, type PortalEnv } from "../../../packages/shared/src";
import { JobLock } from "./lock";
import { dueJobs, type ScheduledJob } from "./schedule";

export { JobLock };

type JobLockStub = DurableObjectStub<JobLock>;

export interface Env extends PortalEnv {
  JOB_LOCK: DurableObjectNamespace<JobLock>;
  SCHEDULER_ENABLED?: string;
  PAUSE_EVENT_JOBS?: string;
  REMINDER_HOUR_UTC?: string;
  DISABLED_JOBS?: string;
}

/** "errors": the job finished but logged errors it swallowed (see internal.py). */
export type RunOutcome = "ok" | "errors" | "skipped-locked" | "skipped-busy" | "failed";

export async function runJob(job: ScheduledJob, env: Env, holder: string): Promise<RunOutcome> {
  const stub = env.JOB_LOCK.get(env.JOB_LOCK.idFromName(job.job)) as unknown as JobLockStub;
  const lease = await stub.acquire(holder, job.leaseSeconds * 1000);
  if (!lease.acquired) {
    log("info", "job still running elsewhere; skipped", { job: job.job, heldBy: lease.heldBy });
    return "skipped-locked";
  }
  const started = Date.now();
  try {
    const qs = new URLSearchParams({
      passes: String(job.passes ?? 1),
      pass_interval: String(job.passIntervalSeconds ?? 30),
    });
    const resp = await portalRequest(env, `/api/internal/jobs/${job.job}?${qs}`, { method: "POST" });
    if (resp.status === 409) return "skipped-busy";
    if (!resp.ok) {
      log("error", "job failed", { job: job.job, status: resp.status, ms: Date.now() - started });
      return "failed";
    }
    const body = (await resp.json().catch(() => ({}))) as { status?: string; errors?: number; error_loggers?: string[] };
    if (body.status === "errors") {
      log("warn", "job finished with logged errors", {
        job: job.job, errors: body.errors, loggers: body.error_loggers, ms: Date.now() - started,
      });
      return "errors";
    }
    log("info", "job ok", { job: job.job, ms: Date.now() - started });
    return "ok";
  } catch (err) {
    log("error", "job request error", { job: job.job, error: String(err) });
    return "failed";
  } finally {
    await stub.release(holder);
  }
}

export function optionsFrom(env: Env) {
  const hour = env.REMINDER_HOUR_UTC ? Number(env.REMINDER_HOUR_UTC) : undefined;
  return {
    pauseEventJobs: env.PAUSE_EVENT_JOBS === "true",
    reminderHourUtc: hour !== undefined && Number.isInteger(hour) && hour >= 0 && hour < 24 ? hour : undefined,
    disabled: new Set((env.DISABLED_JOBS ?? "").split(",").map((s) => s.trim()).filter(Boolean)),
  };
}

export async function runDue(when: Date, env: Env): Promise<Record<string, RunOutcome>> {
  if (env.SCHEDULER_ENABLED !== "true") return {};
  const jobs = dueJobs(when, optionsFrom(env));
  // Unique per invocation: Cron Triggers can deliver the same tick twice, and
  // a holder derived only from the tick time would let the duplicate take the
  // lease again (and its release would free the first run's lease).
  const holder = `cron-${when.toISOString()}-${crypto.randomUUID()}`;
  const results = await Promise.all(jobs.map(async (j) => [j.job, await runJob(j, env, holder)] as const));
  return Object.fromEntries(results);
}

export default {
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(runDue(new Date(controller.scheduledTime), env).then((r) => {
      if (Object.keys(r).length) log("info", "cron tick", { at: new Date(controller.scheduledTime).toISOString(), results: r });
    }));
  },
} satisfies ExportedHandler<Env>;
