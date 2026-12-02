"""Phase 1 end-to-end scenarios: webhooks Worker -> Queue -> consumer -> Postgres / portal.

Run by cloudflare/e2e/run_phase1.sh, which starts Postgres, the portal
container and `wrangler dev` first. Needs `cryptography` (backend requirements).

Signs requests exactly as SendGrid (ECDSA P-256, DER, over timestamp + body)
and the Keycloak events plugin (HMAC-SHA256 hex) do, using a throwaway key
pair the runner generated. Checks results directly in the database.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

WORKER = os.environ["E2E_WORKER_URL"]
PG = os.environ["E2E_PG_CONTAINER"]
DB = os.environ["E2E_DB"]
PORTAL_CONTAINER = os.environ["E2E_PORTAL_CONTAINER"]
PORTAL_URL = os.environ["E2E_PORTAL_URL"]
KC_SECRET = os.environ["E2E_KEYCLOAK_SECRET"]
with open(os.environ["E2E_SENDGRID_PRIVATE_KEY"], "rb") as fh:
    SG_KEY = serialization.load_pem_private_key(fh.read(), password=None)

results: list[tuple[str, bool, str]] = []


def sql(query: str) -> str:
    out = subprocess.run(
        ["docker", "exec", PG, "psql", "-U", "postgres", "-d", DB, "-qAtc", query],
        check=True, capture_output=True, text=True,
    )
    return out.stdout.strip()


def post(path: str, body: bytes, headers: dict[str, str]) -> int:
    req = urllib.request.Request(f"{WORKER}{path}", data=body, method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def sendgrid(events: list[dict], *, ts: int | None = None, tamper: bool = False, sign: bool = True) -> int:
    body = json.dumps(events).encode()
    timestamp = str(ts if ts is not None else int(time.time()))
    headers = {}
    if sign:
        sig = SG_KEY.sign(timestamp.encode() + body, ec.ECDSA(hashes.SHA256()))
        headers = {
            "X-Twilio-Email-Event-Webhook-Signature": base64.b64encode(sig).decode(),
            "X-Twilio-Email-Event-Webhook-Timestamp": timestamp,
        }
    return post("/api/webhooks/sendgrid", body + (b" " if tamper else b""), headers)


def keycloak(event: dict, *, bad_sig: bool = False) -> int:
    body = json.dumps(event).encode()
    sig = hmac.new(KC_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return post("/api/webhooks/keycloak", body, {"X-Keycloak-Signature": "0" * 64 if bad_sig else sig})


def wait_for(desc: str, check, timeout: float = 30, interval: float = 1) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(interval)
    return False


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}{('  -- ' + detail) if detail else ''}", flush=True)


def events_count() -> int:
    return int(sql("SELECT count(*) FROM email_events"))


def user(email: str) -> tuple[str, int]:
    status, ts = sql(f"SELECT email_status, coalesce(email_status_timestamp,0) FROM users WHERE email = '{email}'").split("|")
    return status, int(ts)


def kc_logins() -> int:
    return int(sql("SELECT count(*) FROM audit_logs WHERE action = 'KEYCLOAK_LOGIN'"))


def portal_healthy() -> bool:
    try:
        with urllib.request.urlopen(f"{PORTAL_URL}/health", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def main() -> int:
    now = int(time.time())
    batch = [
        {"email": "alice@e2e.test", "event": "delivered", "sg_event_id": "e2e-1", "sg_message_id": "m1", "timestamp": now},
        {"email": "Bob.Jones@Gmail.com", "event": "bounce", "sg_event_id": "e2e-2", "reason": "550", "timestamp": now},
        {"email": "carol@e2e.test", "event": "open", "sg_event_id": "e2e-3", "timestamp": now},
        {"email": "stranger@e2e.test", "event": "processed", "sg_event_id": "e2e-4", "timestamp": now},
    ]

    # 1. Signed batch is stored; statuses follow the existing rules.
    code = sendgrid(batch)
    stored = wait_for("4 events", lambda: events_count() == 4)
    record("1. signed SendGrid batch -> 200, 4 rows in email_events", code == 200 and stored, f"HTTP {code}, rows={events_count()}")
    a, b, c = user("alice@e2e.test"), user("bob.jones@gmail.com"), user("carol@e2e.test")
    record("1. statuses: delivered->GOOD, bounce via gmail-normalized address->BOUNCED, open unchanged",
           a == ("GOOD", now) and b == ("BOUNCED", now) and c[0] == "GOOD", f"alice={a} bob={b} carol={c}")
    linked = sql("SELECT count(*) FROM email_events WHERE user_id IS NOT NULL")
    record("1. events linked to known users (3 of 4)", linked == "3", f"linked={linked}")

    # 2. SendGrid retry of the same events (new timestamp/signature) adds nothing.
    code = sendgrid(batch)
    time.sleep(8)  # > consumer max_batch_timeout
    record("2. retry of the same batch -> 200, still 4 rows", code == 200 and events_count() == 4, f"HTTP {code}, rows={events_count()}")

    # 3. Rejections at intake (nothing queued).
    bad = sendgrid([{"email": "x@e2e.test", "event": "open", "sg_event_id": "e2e-bad"}], tamper=True)
    stale = sendgrid([{"email": "x@e2e.test", "event": "open", "sg_event_id": "e2e-stale"}], ts=now - 3600)
    unsigned = sendgrid([{"email": "x@e2e.test", "event": "open", "sg_event_id": "e2e-unsigned"}], sign=False)
    kc_bad = keycloak({"type": "access.LOGIN", "authDetails": {"username": "kcuser"}}, bad_sig=True)
    time.sleep(6)
    record("3. tampered body 401, stale timestamp 400, unsigned 401, bad Keycloak HMAC 401; nothing stored",
           (bad, stale, unsigned, kc_bad) == (401, 400, 401, 401) and events_count() == 4,
           f"codes={bad},{stale},{unsigned},{kc_bad} rows={events_count()}")

    # 4. Large batch is split across queue messages and fully stored.
    big = [{"email": f"bulk{i}@e2e.test", "event": "delivered", "sg_event_id": f"e2e-bulk-{i}",
            "timestamp": now, "pad": "x" * 600} for i in range(400)]
    code = sendgrid(big)
    stored = wait_for("404 events", lambda: events_count() == 404, timeout=45)
    record("4. 400-event batch (~260 KB, several queue messages) fully stored", code == 200 and stored,
           f"HTTP {code}, rows={events_count()}")

    # 5. Keycloak login goes through the queue to the portal and is audited.
    code = keycloak({"type": "access.LOGIN", "authDetails": {"username": "kcuser", "clientId": "web", "ipAddress": "203.0.113.7"}})
    audited = wait_for("1 login", lambda: kc_logins() == 1)
    record("5. Keycloak LOGIN -> 200 -> portal /api/internal -> KEYCLOAK_LOGIN audit row", code == 200 and audited,
           f"HTTP {code}, audits={kc_logins()}")

    # 6. Portal down: accepted at the edge, retried by the queue, delivered once the portal is back.
    subprocess.run(["docker", "stop", "-t", "2", PORTAL_CONTAINER], check=True, capture_output=True)
    code = keycloak({"type": "access.LOGIN", "authDetails": {"username": "kcuser", "clientId": "web"}})
    time.sleep(8)
    during = kc_logins()
    subprocess.run(["docker", "start", PORTAL_CONTAINER], check=True, capture_output=True)
    wait_for("portal healthy", portal_healthy, timeout=60)
    delivered = wait_for("2 logins", lambda: kc_logins() == 2, timeout=120, interval=2)
    record("6. portal down: webhook still 200, nothing lost; delivered by retry after restart",
           code == 200 and during == 1 and delivered, f"HTTP {code}, audits during outage={during}, after={kc_logins()}")

    # 7. Database down for the SendGrid path: retried until Postgres is back.
    subprocess.run(["docker", "pause", PG], check=True, capture_output=True)
    code = sendgrid([{"email": "alice@e2e.test", "event": "spamreport", "sg_event_id": "e2e-db-down", "timestamp": now + 5}])
    time.sleep(10)
    subprocess.run(["docker", "unpause", PG], check=True, capture_output=True)
    stored = wait_for("db-down event", lambda: sql("SELECT count(*) FROM email_events WHERE sendgrid_event_id='e2e-db-down'") == "1",
                      timeout=150, interval=3)
    record("7. Postgres unavailable: webhook still 200; event stored by retry; status updated",
           code == 200 and stored and user("alice@e2e.test")[0] == "SPAM_REPORTED", f"HTTP {code}, alice={user('alice@e2e.test')}")

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
