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
    unwrap_jal_zip,
)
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
