"""Orphan VPN config sweep (#17) and import cleanup.

- The retention rule deletes only vpn-configs/ files that no credential
  references and that are older than the grace period.
- Dry run deletes nothing; delete failures are counted.
- It is skipped unless R2 is configured, not stubbed, and R2_SWEEP_BUCKET
  names this exact bucket.
- A failed import chunk deletes the files it already uploaded.

R2 is faked at the client boundary (``R2Client.from_settings``).
"""
import io
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.models.event import Event, generate_slug
from app.models.vpn import VPNCredential
from app.models.vpn_import_job import VPNImportJob, VPNImportJobStatus
from app.services.retention_service import ORPHAN_VPN_CONFIG_GRACE_HOURS, RetentionService
from app.services.vpn_import_service import VPNImportService
from app.utils.r2_client import R2Client

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NOW = datetime(2030, 3, 1, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(hours=ORPHAN_VPN_CONFIG_GRACE_HOURS + 1)
NEW = NOW - timedelta(hours=ORPHAN_VPN_CONFIG_GRACE_HOURS - 1)


class FakeR2:
    def __init__(self):
        self.objects: dict[str, datetime] = {}
        self.blobs: dict[str, bytes] = {}
        self.fail: set[str] = set()
        self.deleted: list[str] = []
        self.bucket = "own-bucket"

    def list_objects(self, prefix):
        return [(k, t) for k, t in sorted(self.objects.items()) if k.startswith(prefix)]

    def put_object(self, key, data, content_type=None):
        self.objects[key] = datetime.now(timezone.utc)
        self.blobs[key] = bytes(data)
        return True

    def get_object(self, key):
        return self.blobs.get(key)

    def delete_object(self, key):
        if key in self.fail:
            return False
        self.deleted.append(key)
        self.objects.pop(key, None)
        return True


@pytest.fixture
def r2(monkeypatch):
    fake = FakeR2()
    monkeypatch.setattr(R2Client, "from_settings", classmethod(lambda cls: fake))
    monkeypatch.delenv("STAGING_STUB_EXTERNALS", raising=False)
    return fake


def _settings(test_settings, **over):
    base = {"R2_ACCOUNT_ID": "a", "R2_ACCESS_KEY_ID": "b", "R2_SECRET_ACCESS_KEY": "c",
            "R2_BUCKET": "own-bucket", "R2_SWEEP_BUCKET": "own-bucket"}
    base.update(over)
    return test_settings.model_copy(update=base)


def _cred(n, r2_key):
    return VPNCredential(interface_ip=f"10.252.0.{n}/32", ipv4_address=f"10.252.0.{n}",
                         private_key=f"key-{n}", endpoint="vpn.example.org:51820", key_type="vpn",
                         is_available=True, r2_key=r2_key)


@pytest_asyncio.fixture
async def layout(db_session, r2):
    """Referenced (old), unreferenced-old, unreferenced-new, a file outside the
    prefix, and a referenced key whose row's file is new."""
    db_session.add_all([_cred(1, "vpn-configs/1.conf"), _cred(2, "vpn-configs/2.conf"),
                        _cred(3, None)])
    await db_session.commit()
    r2.objects.update({
        "vpn-configs/1.conf": OLD,          # referenced
        "vpn-configs/2.conf": NEW,          # referenced
        "vpn-configs/3.conf": OLD,          # row 3 exists but references nothing: orphan
        "vpn-configs/900.conf": OLD,        # no row: orphan
        "vpn-configs/901.conf": NEW,        # no row yet (import mid-chunk): too new
        "vpn-import-jobs/x.zip": OLD,       # other prefix: never listed
        "exports/1/a.zip": OLD,
    })
    return r2


async def test_deletes_only_old_unreferenced_files(db_session, test_settings, layout):
    svc = RetentionService(db_session, settings=_settings(test_settings), now=NOW)
    result = await svc.purge_orphan_vpn_configs(dry_run=False)
    assert result == {"deleted": 2, "scanned": 5}
    assert sorted(layout.deleted) == ["vpn-configs/3.conf", "vpn-configs/900.conf"]
    assert "vpn-configs/901.conf" in layout.objects and "vpn-import-jobs/x.zip" in layout.objects


async def test_dry_run_deletes_nothing(db_session, test_settings, layout):
    svc = RetentionService(db_session, settings=_settings(test_settings), now=NOW)
    assert await svc.purge_orphan_vpn_configs(dry_run=True) == {"deleted": 2, "scanned": 5}
    assert layout.deleted == []


async def test_delete_failures_are_counted(db_session, test_settings, layout):
    layout.fail.add("vpn-configs/900.conf")
    svc = RetentionService(db_session, settings=_settings(test_settings), now=NOW)
    assert await svc.purge_orphan_vpn_configs(dry_run=False) == {"deleted": 1, "scanned": 5, "failed": 1}


@pytest.mark.parametrize("over", [
    {"R2_SWEEP_BUCKET": ""},                    # not confirmed
    {"R2_SWEEP_BUCKET": "prod-bucket"},         # confirms a different bucket
    {"R2_ACCESS_KEY_ID": ""},                   # R2 not configured
])
async def test_skipped_unless_bucket_confirmed(db_session, test_settings, layout, over):
    svc = RetentionService(db_session, settings=_settings(test_settings, **over), now=NOW)
    assert await svc.purge_orphan_vpn_configs(dry_run=False) == {"skipped": True, "deleted": 0}
    assert layout.deleted == []


async def test_skipped_when_externals_stubbed(db_session, test_settings, layout, monkeypatch):
    monkeypatch.setenv("STAGING_STUB_EXTERNALS", "true")
    svc = RetentionService(db_session, settings=_settings(test_settings), now=NOW)
    assert (await svc.purge_orphan_vpn_configs(dry_run=False))["skipped"]
    assert layout.deleted == []


async def test_run_all_includes_the_rule(db_session, test_settings, layout):
    svc = RetentionService(db_session, settings=_settings(test_settings), now=NOW)
    results = await svc.run_all(dry_run=True)
    assert results["orphan_vpn_configs"] == {"deleted": 2, "scanned": 5}
    assert layout.deleted == []


# --------------------------------------------------------------------------- import cleanup

CONF = """[Interface]
PrivateKey = {key}
Address = 10.252.1.{n}/32

[Peer]
PublicKey = HIgo9xNzJMWLKASShiTqIybxZ0U3wGLiUeJ1PKf8ykw=
Endpoint = vpn.example.org:51820
AllowedIPs = 10.0.0.0/8
"""


def _zip(n):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(n):
            zf.writestr(f"c{i}.conf", CONF.format(key=f"k{i:02d}" + "B" * 40, n=i))
    return buf.getvalue()


async def test_failed_import_chunk_deletes_its_uploads(db_session, r2, monkeypatch):
    event = Event(name="Sweep Import 2030", slug=generate_slug("Sweep Import 2030"), year=2030,
                  is_active=True, terms_version="1.0")
    db_session.add(event)
    await db_session.commit()

    svc = VPNImportService(db_session)
    job = await svc.stage_upload(_zip(3), "x.zip", "USER_REQUESTABLE", None, None, event_id=event.id)
    await db_session.commit()

    orig_chunk = VPNImportService._process_chunk

    async def chunk_then_fail(self, zf, chunk, job, uploaded=None):
        await orig_chunk(self, zf, chunk, job, uploaded)
        raise RuntimeError("simulated failure after upload, before commit")

    monkeypatch.setattr(VPNImportService, "_process_chunk", chunk_then_fail)
    job = await db_session.get(VPNImportJob, job.id)
    await svc.process_job(job)

    assert job.status == VPNImportJobStatus.FAILED.value
    config_keys = [k for k in r2.blobs if k.startswith("vpn-configs/")]
    assert len(config_keys) == 3
    assert sorted(k for k in r2.deleted if k.startswith("vpn-configs/")) == sorted(config_keys)
    assert not [k for k in r2.objects if k.startswith("vpn-configs/")]
    db_session.expire_all()
    assert (await db_session.execute(
        select(func.count(VPNCredential.id)).where(VPNCredential.ipv4_address.like("10.252.1.%"))
    )).scalar() == 0
