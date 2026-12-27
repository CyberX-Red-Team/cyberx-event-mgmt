"""Filling and converting a CPE certificate: the template gains no headers or
footers, text is never lost to a second page, and a failed conversion says why."""
import io
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from docx import Document
from docx.enum.section import WD_ORIENT
from pypdf import PdfReader
from reportlab.pdfgen import canvas

from app.services.cpe_certificate_service import CPECertificateService

CERT = SimpleNamespace(certificate_number="CX-2029-TEST", created_at=datetime(2029, 3, 5))
USER = SimpleNamespace(first_name="Avery", last_name="Testperson")
EVENT = SimpleNamespace(start_date=datetime(2029, 3, 1), end_date=datetime(2029, 3, 3))


@pytest.fixture
def service():
    s = CPECertificateService.__new__(CPECertificateService)
    s.settings = SimpleNamespace(
        CPE_SIGNER_1_NAME="Signer One", CPE_SIGNER_2_NAME="Signer Two",
        CPE_CONVERSION_MODE="gotenberg", GOTENBERG_URL="http://gotenberg.test",
    )
    return s


def _template(header: str = "", footer: str = "") -> bytes:
    doc = Document()
    doc.sections[0].orientation = WD_ORIENT.LANDSCAPE
    doc.add_paragraph("Awarded to {{PARTICIPANT_NAME}}")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "{{CERT_ID}}"
    if header:
        doc.sections[0].header.paragraphs[0].text = header
    if footer:
        doc.sections[0].footer.paragraphs[0].text = footer
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _pdf(pages: int) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(792, 612))
    for n in range(pages):
        c.drawString(100, 140, f"Signature {n + 1}")
        c.showPage()
    c.save()
    return buf.getvalue()


def _answer(monkeypatch, status: int, **body):
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(status, **body))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))


def test_filling_adds_no_headers_or_footers(service):
    doc = Document(io.BytesIO(service._fill_template(CERT, USER, EVENT, _template())))
    assert doc.paragraphs[0].text == "Awarded to Avery Testperson"
    assert doc.tables[0].cell(0, 0).text == "CX-2029-TEST"
    assert "headerReference" not in doc.element.xml
    assert "footerReference" not in doc.element.xml


def test_existing_headers_and_footers_are_filled(service):
    filled = service._fill_template(CERT, USER, EVENT, _template("No. {{CERT_ID}}", "{{DATE_ISSUED}}"))
    section = Document(io.BytesIO(filled)).sections[0]
    assert section.header.paragraphs[0].text == "No. CX-2029-TEST"
    assert section.footer.paragraphs[0].text == "03/05/2029"
    assert section.first_page_header.is_linked_to_previous


def test_a_second_page_is_an_error_instead_of_lost_text():
    with pytest.raises(ValueError, match="takes 2 pages instead of 1"):
        CPECertificateService._overlay_signatures(_pdf(2), None, None)


def test_one_page_gets_its_overlay(monkeypatch):
    # The Canadian flag needs the cairo library, which not every machine has.
    monkeypatch.setattr(CPECertificateService, "_make_canadian_flag", CPECertificateService._make_american_flag)
    out = PdfReader(io.BytesIO(CPECertificateService._overlay_signatures(_pdf(1), None, None)))
    assert len(out.pages) == 1
    assert "Signature 1" in out.pages[0].extract_text()
    assert len(out.pages[0].images) >= 1  # both flags are the same picture here


@pytest.mark.asyncio
async def test_conversion_returns_the_pdf(service, monkeypatch):
    _answer(monkeypatch, 200, content=b"%PDF-1.7")
    assert await service._convert_to_pdf(b"docx") == b"%PDF-1.7"


@pytest.mark.asyncio
@pytest.mark.parametrize("status, error", [(422, ValueError), (500, RuntimeError)])
async def test_a_failed_conversion_says_why(service, monkeypatch, status, error):
    _answer(monkeypatch, status, text="No provided font has U+5C71" + "x" * 1000)
    with pytest.raises(error, match=rf"HTTP {status}\): No provided font has U\+5C71") as e:
        await service._convert_to_pdf(b"docx")
    assert len(str(e.value)) < 400
