import io
import zipfile
from unittest.mock import patch

from src.scraper import attachment_worker as aw
from src.scraper.attachment_worker import AttachmentWorker, wrap_as_tender_zip


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_extract_from_zip_recurses_nested_zip_and_respects_depth_limit():
    inner_zip = _make_zip({"CPS/specs.txt": "Livraison de 10 serveurs rack 2U.".encode("utf-8")})
    outer_zip = _make_zip({
        "AVIS.txt": "Avis d'achat BDC 2026".encode("utf-8"),
        "annexes.zip": inner_zip,
        "__MACOSX/._junk": b"ignore",
    })
    res = AttachmentWorker().extract_from_zip_bytes(outer_zip, archive_name="tender_434965.zip")
    assert res.file_count == 2
    assert "Livraison de 10 serveurs rack 2U." in res.combined_text
    assert any("annexes.zip::CPS/specs.txt" in f.filename for f in res.files)

    # Exceeding max depth stops recursion safely
    deep = _make_zip({"leaf.txt": b"too deep"})
    for idx in range(4):
        deep = _make_zip({f"lvl{idx}.zip": deep})
    res_deep = AttachmentWorker().extract_from_zip_bytes(deep, archive_name="deep.zip")
    assert "too deep" not in res_deep.combined_text


def test_doc_and_docx_fallbacks_work_without_antiword_or_python_docx():
    worker = AttachmentWorker()
    with (
        patch.object(aw, "HAS_ANTIWORD", False),
        patch("src.ingestion.ao.jal_media.extract_doc_text", return_value="Cahier des prescriptions spéciales DOC"),
    ):
        ef_doc = worker._extract_doc(b"\xd0\xcf\x11\xe0fake-ole", "cps.doc")
        assert ef_doc.text == "Cahier des prescriptions spéciales DOC"
        assert ef_doc.extension == "doc"

    with (
        patch.object(aw, "HAS_PYTHON_DOCX", False),
        patch("src.ingestion.ao.jal_media.extract_docx_text", return_value="Bordereau DOCX fallback"),
    ):
        ef_docx = worker._extract_docx(b"PK\x03\x04fake", "bpde.docx")
        assert ef_docx.text == "Bordereau DOCX fallback"


def test_image_inside_zip_runs_ocr_when_available():
    from types import SimpleNamespace

    outer_zip = _make_zip({"scan_page1.png": b"\x89PNG\r\n\x1a\nfake"})
    with (
        patch.object(aw, "HAS_TESSERACT", True),
        patch.object(aw, "HAS_PIL", True),
        patch.object(aw, "Image", SimpleNamespace(open=lambda _: object())),
        patch("src.scraper.attachment_worker._correct_orientation_and_ocr", return_value=("Montant estimé 180 000 DH", 0)),
    ):
        res = AttachmentWorker().extract_from_zip_bytes(outer_zip, archive_name="scan.zip")
        assert res.file_count == 1
        assert res.files[0].ocr_applied is True
        assert "180 000 DH" in res.combined_text


def test_wrap_as_tender_zip_handles_pdf_zip_and_rejects_html():
    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
    wrapped = wrap_as_tender_zip(pdf_bytes, fallback_stem="tender_434965")
    assert wrapped is not None
    assert zipfile.is_zipfile(io.BytesIO(wrapped))
    with zipfile.ZipFile(io.BytesIO(wrapped), "r") as zf:
        assert zf.namelist() == ["tender_434965.pdf"]

    # Existing zip preserved
    existing = _make_zip({"a.txt": b"ok"})
    assert wrap_as_tender_zip(existing, fallback_stem="t") == existing

    # HTML WAF/error shell rejected
    assert wrap_as_tender_zip(b"<!DOCTYPE html><html><body>Error</body></html>", fallback_stem="t") is None


def test_default_max_ocr_pages_covers_long_bdc_like_434965():
    assert aw._DEFAULT_MAX_OCR_PAGES >= 35
