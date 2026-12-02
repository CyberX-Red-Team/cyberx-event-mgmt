/**
 * Lease lock for one job, held in a SQLite-backed Durable Object
 * (one instance per job name: env.JOB_LOCK.idFromName(job)).
 *
 * A Durable Object instance handles one request at a time per input gate,
 * so acquire() is atomic. The lease expires on its own if the holder dies
 * (e.g. the cron invocation is killed), so a crash can't wedge a job.
 */
import { DurableObject } from "cloudflare:workers";

export interface Lease {
  holder: string;
  expiresAt: number;
}

export interface LeaseStorage {
  get(key: string): Promise<Lease | undefined>;
  put(key: string, value: Lease): Promise<void>;
  delete(key: string): Promise<boolean>;
}

const KEY = "lease";

/** Pure lock logic, testable without the Workers runtime. */
export class LeaseLock {
  // Serializes acquire/release so read-then-write is atomic even if calls
  // interleave at await points (Durable Object input gates already prevent
  // that for storage calls; this keeps the lock correct without relying on it).
  private queue: Promise<unknown> = Promise.resolve();

  constructor(private storage: LeaseStorage, private now: () => number = Date.now) {}

  private serial<T>(fn: () => Promise<T>): Promise<T> {
    const run = this.queue.then(fn, fn);
    this.queue = run.catch(() => undefined);
    return run;
  }

  acquire(holder: string, leaseMs: number): Promise<{ acquired: boolean; heldBy?: string; expiresAt?: number }> {
    return this.serial(() => this.acquireNow(holder, leaseMs));
  }

  release(holder: string): Promise<boolean> {
    return this.serial(() => this.releaseNow(holder));
  }

  private async acquireNow(holder: string, leaseMs: number): Promise<{ acquired: boolean; heldBy?: string; expiresAt?: number }> {
    const current = await this.storage.get(KEY);
    const now = this.now();
    if (current && current.expiresAt > now && current.holder !== holder) {
      return { acquired: false, heldBy: current.holder, expiresAt: current.expiresAt };
    }
    const lease = { holder, expiresAt: now + leaseMs };
    await this.storage.put(KEY, lease);
    return { acquired: true, expiresAt: lease.expiresAt };
  }

  private async releaseNow(holder: string): Promise<boolean> {
    const current = await this.storage.get(KEY);
    if (!current || current.holder !== holder) return false;
    await this.storage.delete(KEY);
    return true;
  }
}

export class JobLock extends DurableObject {
  private lock = new LeaseLock(this.ctx.storage as unknown as LeaseStorage);

  acquire(holder: string, leaseMs: number) {
    return this.lock.acquire(holder, leaseMs);
  }

  release(holder: string) {
    return this.lock.release(holder);
  }
}
