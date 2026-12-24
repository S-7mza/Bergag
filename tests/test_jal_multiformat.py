import io
import sys
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.ingestion.ao.jal_media import (
    extract_doc_text,
    extract_docx_text,
    sniff_jal_attachment,
    unwrap_jal_rar,
    unwrap_jal_zip,
)
from scripts.run_jal_archive_wave import find_newer_replacement_tender, is_tgr_homepage_shell
from src.ingestion.ao.jal_teacher import ask_jal_enriched_vision


def _make_docx_bytes(paragraph: str, table_rows: list[list[str]]) -> bytes:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    rows_xml = ""
    for row in table_rows:
        cells = "".join(f"<w:tc><w:p><w:r><w:t>{c}</w:t></w:r></w:p></w:tc>" for c in row)
        rows_xml += f"<w:tr>{cells}</w:tr>"
    doc_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="{ns}">
  <w:body>
    <w:p><w:r><w:t>{paragraph}</w:t></w:r></w:p>
    <w:tbl>{rows_xml}</w:tbl>
  </w:body>
</w:document>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


def test_sniff_jal_attachment_formats():
    assert sniff_jal_attachment(b"%PDF-1.7 data")["kind"] == "pdf"
    assert sniff_jal_attachment(b"\xff\xd8\xff\xe0jpeg")["mime_type"] == "image/jpeg"
    assert sniff_jal_attachment(b"\x89PNG\r\n\x1a\npng")["mime_type"] == "image/png"
    assert sniff_jal_attachment(b"RIFF\x00\x00\x00\x00WEBPvp8")["mime_type"] == "image/webp"

    doc_info = sniff_jal_attachment(
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1ole2",
        content_disposition='attachment; filename="RESULTAT DEFINITIF AOO 43 BP 2026.doc";',
    )
    assert doc_info["kind"] == "doc"
    assert doc_info["ext"] == ".doc"
    assert "RESULTAT DEFINITIF" in doc_info["filename"]

    docx_bytes = _make_docx_bytes("Extrait PV", [["Lot 1", "STE TEST", "120000 DH TTC"]])
    assert sniff_jal_attachment(docx_bytes)["kind"] == "docx"

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("readme.txt", b"hello")
        zf.writestr("avis.pdf", b"%PDF-1.4 " + b"x" * 200)
    assert sniff_jal_attachment(zbuf.getvalue())["kind"] == "zip"

    assert sniff_jal_attachment(b"<!DOCTYPE html><html>error</html>")["kind"] == "html"
    assert sniff_jal_attachment(b"Rar!\x1a\x07\x01\x00data")["kind"] == "rar"
    assert sniff_jal_attachment(b"Rar!\x1a\x07\x01\x00data")["ext"] == ".rar"


def test_extract_docx_and_doc_text_and_unwrap_zip():
    docx_bytes = _make_docx_bytes(
        "RESULTAT DEFINITIF DE L'APPEL D'OFFRES 43/BP/2026",
        [["Attributaire", "Montant TTC"], ["STE ATLAS TRAVAUX", "1 450 200,00 DH"]],
    )
    txt = extract_docx_text(docx_bytes)
    assert "43/BP/2026" in txt
    assert "STE ATLAS TRAVAUX | 1 450 200,00 DH" in txt

    # Synthetic legacy .doc binary with CP1252 prose
    ole_payload = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 32 + (
        "RESULTAT DEFINITIF AOO 43/BP/2026 - Attributaire: STE ATLAS SARL - Montant TTC: 580 000,00 DH".encode("cp1252")
    )
    with patch("src.ingestion.ao.jal_media.shutil.which", return_value=None):
        doc_txt = extract_doc_text(ole_payload)
    assert "STE ATLAS SARL" in doc_txt
    assert "580 000,00 DH" in doc_txt

    # ZIP unwrapping prefers PDF and ignores __MACOSX
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("__MACOSX/._resultat.pdf", b"%PDF-1.4 " + b"x" * 200)
        zf.writestr("notes.txt", b"x" * 300)
        zf.writestr("resultat_officiel.pdf", b"%PDF-1.4 " + b"y" * 400)
    unwrapped = unwrap_jal_zip(zbuf.getvalue())
    assert unwrapped is not None
    raw, name = unwrapped
    assert name == "resultat_officiel.pdf"
    assert raw.startswith(b"%PDF-1.4")


@pytest.mark.asyncio
async def test_vision_passes_custom_image_mime_type():
    captured = {}

    async def fake_generate_content(*, model, contents, config):
        captured["prompt"] = contents[1]
        return SimpleNamespace(
            text='{"results":[{"index":1,"outcome":"attribue","winner_names":["SCAN CO"],"amount_mad":90000.0,"tax_basis":"ttc"}]}',
            usage_metadata=SimpleNamespace(prompt_token_count=500, candidates_token_count=120),
        )

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate_content)
    fake_genai = MagicMock()
    fake_genai.Client.return_value = fake_client
    fake_types = MagicMock()
    fake_types.Part.from_bytes.side_effect = lambda *, data, mime_type: {"len": len(data), "mime_type": mime_type}
    fake_types.GenerateContentConfig.side_effect = lambda **kw: SimpleNamespace(**kw)
    fake_genai.types = fake_types

    with patch.dict(sys.modules, {"google": MagicMock(genai=fake_genai), "google.genai": fake_genai, "google.genai.types": fake_types}):
        res = await ask_jal_enriched_vision(
            tender_id=10001067823,
            reference="43/BP/2026",
            pdf_bytes=b"\xff\xd8\xff\xe0fakejpg",
            mime_type="image/jpeg",
            api_key="test-key",
        )

    fake_types.Part.from_bytes.assert_called_once_with(data=b"\xff\xd8\xff\xe0fakejpg", mime_type="image/jpeg")
    assert "image" in captured["prompt"]
    assert res["record"]["winner_names"] == ["SCAN CO"]


def test_unwrap_jal_rar_handles_missing_and_present_bsdtar():
    # Missing all binaries -> returns None cleanly
    with patch("src.ingestion.ao.jal_media.shutil.which", return_value=None):
        assert unwrap_jal_rar(b"Rar!\x1a\x07\x00fake") is None

    # Mocked bsdtar extracting a PDF into output dir
    def fake_run(cmd, **kwargs):
        out_dir = cmd[cmd.index("-C") + 1]
        from pathlib import Path
        (Path(out_dir) / "notes.txt").write_bytes(b"n" * 200)
        (Path(out_dir) / "RESULTAT.pdf").write_bytes(b"%PDF-1.4 " + b"r" * 400)
        return SimpleNamespace(returncode=0)

    with patch("src.ingestion.ao.jal_media.shutil.which", side_effect=lambda b: "/usr/bin/bsdtar" if b == "bsdtar" else None), \
         patch("src.ingestion.ao.jal_media.subprocess.run", side_effect=fake_run):
        res = unwrap_jal_rar(b"Rar!\x1a\x07\x00fake")

    assert res is not None
    raw, name = res
    assert name == "RESULTAT.pdf"
    assert raw.startswith(b"%PDF-1.4")


@pytest.mark.asyncio
async def test_tgr_homepage_shell_and_replacement_lookup():
    fake_home = "<html><span>0</span> <div>consultations en ligne</div> <span>0</span> entités publiques inscrites</html>" + (" " * 50000)
    real_page = "<html>EntrepriseDownloadAvisJAL idAvis=123</html>" + (" " * 120000)
    assert is_tgr_homepage_shell(fake_home) is True
    assert is_tgr_homepage_shell(real_page) is False
    assert is_tgr_homepage_shell("") is False

    res_mock = MagicMock()
    res_mock.first.return_value = (10001075889,)
    session = AsyncMock()
    session.execute = AsyncMock(return_value=res_mock)

    rep = await find_newer_replacement_tender(
        session,
        tender_id=10001074621,
        org_acronyme="f4g",
        reference="35/2026/DRAIRSK/BG",
    )
    assert rep == 10001075889
    assert await find_newer_replacement_tender(session, tender_id=1, org_acronyme="", reference="X") is None


@pytest.mark.asyncio
async def test_persist_micro_batch_annule_does_not_raise_unbound_local():
    import uuid
    from scripts.run_jal_archive_wave import _persist_micro_batch
    from src.ingestion.ao.jal_rules import JalExtraction

    aw_obj = SimpleNamespace(
        id=uuid.uuid4(),
        winner_name="Attribué (Voir Avis AO)",
        amount_ttc=0.0,
        extraction_method=None,
        verification_status=None,
        published_at=None,
    )
    aw_res = MagicMock()
    aw_res.scalar_one_or_none.return_value = aw_obj
    out_res = MagicMock()
    out_res.scalar_one_or_none.return_value = None
    det_res = MagicMock()
    det_res.scalar_one_or_none.return_value = None

    fake_session = AsyncMock()
    fake_session.add = MagicMock()
    fake_session.flush = AsyncMock()
    fake_session.commit = AsyncMock()
    fake_session.execute = AsyncMock(side_effect=[aw_res, det_res, out_res])
    fake_session.__aenter__ = AsyncMock(return_value=fake_session)
    fake_session.__aexit__ = AsyncMock(return_value=None)

    stats = {"saved_to_ao_jal_extractions": 0, "award_lots_synced": 0, "awards_healed_dates": 0, "date_guard_skipped": 0, "no_pdf_marked": 0, "replaced_linked": 0, "non_pdf_unsupported_marked": 0}
    pending = [{
        "item": {"award_id": str(aw_obj.id), "tender_id": 10001060000, "ref_consultation": 1060000, "pdf_url": "https://example.test/a.pdf", "pdf_sha256": "abc", "pdf_local_path": None},
        "rec": {"doc_type": "annulation", "outcome": "annule", "cancellation_reason": "Vice de procédure"},
        "ext": JalExtraction(outcome="annule", winner_names=[], amount_mad=None, tax_basis="unknown", is_multi_lot=False, source="llm_vision"),
        "extractor_kind": "llm_vision",
        "ocr_text": None,
        "ocr_applied": False,
        "anchor_verified": True,
        "tokens_in": 100,
        "tokens_out": 20,
        "cost_usd": 0.001,
    }]

    with patch("scripts.run_jal_archive_wave.async_session_factory", return_value=fake_session), \
         patch("scripts.run_jal_archive_wave.sync_ao_award_lots", new=AsyncMock(return_value=0)):
        changed = await _persist_micro_batch(
            pending, [], model="gemini-3.5-flash-lite", prompt_version="jal_extract_v1", apply_db=True, stats=stats
        )

    assert changed is True
    assert aw_obj.extraction_method == "jal_annule"
    assert stats["saved_to_ao_jal_extractions"] == 1
