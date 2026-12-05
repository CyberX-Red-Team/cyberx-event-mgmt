"""Stub flag for external client calls.

When STAGING_STUB_EXTERNALS is set, destructive external calls (R2 object
deletes, sidecar deletes, cloud-provider VM deletes) are skipped and logged
instead. It was for staging while its DB was a copy of production's and pointed
at production resources. Staging now has its own data, R2 bucket and keys, and
DigitalOcean deletes are limited to droplets tagged for the caller's
environment, so the flag is off; keep it only as an escape hatch.

DB mutations still run as normal; only external side-effects are
isolated. Production deployments must never set this flag.
"""
import os


def externals_stubbed() -> bool:
    return os.getenv("STAGING_STUB_EXTERNALS", "").lower() in ("1", "true", "yes")
