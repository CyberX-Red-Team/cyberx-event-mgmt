/**
 * When each portal job runs under SCHEDULER_MODE=external.
 *
 * One Cron Trigger ("* * * * *") fires every minute; dueJobs() picks what to
 * run in that minute. Names must match backend/app/tasks/registry.py
 * (backend/tests/unit/test_internal_routes.py checks this).
 *
 * Differences from APScheduler, on purpose:
 *  - 30-second jobs run once a minute with passes=2 (the portal runs the job,
 *    waits 30s, runs it again). Cron Triggers have 1-minute granularity.
 *  - Daily jobs run at fixed UTC times instead of "24h after the last deploy".
 *  - invitation_reminders runs at a fixed daytime hour (REMINDER_HOUR_UTC,
 *    default 15:00 UTC = 10:00 US Eastern standard time) instead of
 *    whenever the process happened to start.
 */

export interface ScheduledJob {
  job: string;
  /** Run when minutes-since-midnight-UTC % everyMinutes === offset. */
  everyMinutes?: number;
  offsetMinutes?: number;
  /** Run daily at this UTC time. hour may be overridden per job via vars. */
  at?: { hour: number; minute: number };
  passes?: number;
  passIntervalSeconds?: number;
  /** Skipped while PAUSE_EVENT_JOBS="true" (between events). */
  eventOnly: boolean;
  /** Lock lease; longer than the job's worst case so overlap is impossible. */
  leaseSeconds: number;
}

export const SCHEDULE: ScheduledJob[] = [
  { job: "email_discovery", everyMinutes: 120, offsetMinutes: 3, eventOnly: true, leaseSeconds: 900 },
  { job: "email_batch_processor", everyMinutes: 15, eventOnly: true, leaseSeconds: 900 },
  { job: "session_cleanup", everyMinutes: 60, offsetMinutes: 7, eventOnly: false, leaseSeconds: 600 },
  { job: "invitation_reminders", at: { hour: 15, minute: 0 }, eventOnly: true, leaseSeconds: 1800 },
  { job: "instance_status_sync", everyMinutes: 1, passes: 2, passIntervalSeconds: 30, eventOnly: true, leaseSeconds: 120 },
  { job: "instance_full_sync", everyMinutes: 2, offsetMinutes: 1, eventOnly: true, leaseSeconds: 300 },
  { job: "redirector_status_sync", everyMinutes: 2, eventOnly: true, leaseSeconds: 300 },
  { job: "license_slot_reaper", everyMinutes: 1, eventOnly: true, leaseSeconds: 120 },
  { job: "keycloak_sync", everyMinutes: 5, offsetMinutes: 2, eventOnly: true, leaseSeconds: 300 },
  { job: "agent_task_timeout", everyMinutes: 5, offsetMinutes: 4, eventOnly: true, leaseSeconds: 300 },
  { job: "vpn_import", everyMinutes: 1, passes: 2, passIntervalSeconds: 30, eventOnly: false, leaseSeconds: 900 },
  { job: "vpn_import_cleanup", at: { hour: 4, minute: 10 }, eventOnly: false, leaseSeconds: 600 },
  { job: "vpn_delete", everyMinutes: 1, passes: 2, passIntervalSeconds: 30, eventOnly: false, leaseSeconds: 900 },
  { job: "vpn_delete_cleanup", at: { hour: 4, minute: 20 }, eventOnly: false, leaseSeconds: 600 },
  { job: "data_retention", at: { hour: 3, minute: 30 }, eventOnly: false, leaseSeconds: 3600 },
];

export interface ScheduleOptions {
  pauseEventJobs?: boolean;
  /** Override invitation_reminders' hour (REMINDER_HOUR_UTC). */
  reminderHourUtc?: number;
  /** Comma-separated job names to never run (DISABLED_JOBS). */
  disabled?: Set<string>;
}

export function dueJobs(when: Date, opts: ScheduleOptions = {}): ScheduledJob[] {
  const minuteOfDay = when.getUTCHours() * 60 + when.getUTCMinutes();
  return SCHEDULE.filter((j) => {
    if (opts.disabled?.has(j.job)) return false;
    if (opts.pauseEventJobs && j.eventOnly) return false;
    if (j.at) {
      const hour = j.job === "invitation_reminders" && opts.reminderHourUtc !== undefined ? opts.reminderHourUtc : j.at.hour;
      return when.getUTCHours() === hour && when.getUTCMinutes() === j.at.minute;
    }
    if (j.everyMinutes) return minuteOfDay % j.everyMinutes === (j.offsetMinutes ?? 0) % j.everyMinutes;
    return false;
  });
}
