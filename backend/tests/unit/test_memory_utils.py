"""Process memory readings used by the CPE bulk jobs' progress logs."""
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.utils.memory import memory_mib, memory_note, parse_status

STATUS = """Name:\tpython3
VmPeak:\t  612340 kB
VmSize:\t  598000 kB
VmHWM:\t  184320 kB
VmRSS:\t  145715 kB
Threads:\t4
"""


def test_parse_status_reads_rss_and_peak_in_mib():
    assert parse_status(STATUS) == {"rss_mib": 142.3, "peak_mib": 180.0}


@pytest.mark.parametrize("text", ["", "VmRSS:\t100 kB\n", "VmHWM:\t100 kB\n", "VmRSS:\tx kB\nVmHWM:\t1 kB\n"])
def test_parse_status_incomplete_returns_none(text):
    assert parse_status(text) is None


def test_memory_mib_reads_file(tmp_path):
    f = tmp_path / "status"
    f.write_text(STATUS)
    assert memory_mib(str(f)) == {"rss_mib": 142.3, "peak_mib": 180.0}
    assert memory_note(str(f)) == "rss=142.3 MiB peak=180.0 MiB"


def test_missing_proc_is_not_an_error(tmp_path):
    missing = str(tmp_path / "nope")
    assert memory_mib(missing) is None
    assert memory_note(missing) == "memory n/a"


async def test_bulk_issue_logs_start_progress_and_done(monkeypatch, caplog):
    from app.services import cpe_certificate_service as svc_mod

    monkeypatch.setattr(svc_mod, "memory_note", lambda: "rss=1 MiB peak=2 MiB")
    monkeypatch.setattr(svc_mod, "BULK_PROGRESS_EVERY", 2)

    session = MagicMock()
    session.get = AsyncMock(return_value=MagicMock(id=7))
    session.commit = AsyncMock()
    service = svc_mod.CPECertificateService(session)
    # Every user already has a certificate: exercises the loop without PDF work.
    existing = MagicMock(status="issued", certificate_number="CX-2029-0001")
    monkeypatch.setattr(service, "_get_existing_certificate", AsyncMock(return_value=existing))

    with caplog.at_level(logging.INFO, logger=svc_mod.__name__):
        result = await service.bulk_issue(event_id=7, user_ids=[1, 2, 3, 4, 5], issued_by_user_id=1)

    assert len(result["skipped_existing"]) == 5
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("CPE bulk issue")]
    assert lines[0] == "CPE bulk issue: start event=7 users=5 rss=1 MiB peak=2 MiB"
    assert [line.split(" (")[0] for line in lines[1:3]] == ["CPE bulk issue: 2/5", "CPE bulk issue: 4/5"]
    assert lines[-1].startswith("CPE bulk issue: done event=7 issued=0 skipped=5 failed=0")
    assert lines[-1].endswith("rss=1 MiB peak=2 MiB")
