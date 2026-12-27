"""Regression test for AO 7MB scanned ZIP upload (#10001058064): never block HTTP on OCR/reclassify."""

import io
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import UploadFile


def _make_zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("CPS_AO_22_2026.pdf", b"%PDF-1.4\n%%EOF\n")
        zf.writestr("RC_AO_22_2026.pdf", b"%PDF-1.4\n%%EOF\n")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_ao_zip_upload_returns_without_blocking_on_reclassify(tmp_path, monkeypatch):
    from src.api.routes import attachments

    monkeypatch.chdir(tmp_path)
    zip_bytes = _make_zip_bytes()

    tender = SimpleNamespace(
        portal_id=10001058064,
        source_type="ao",
        attachment_available=False,
        attachment_url="https://www.marchespublics.gov.ma/test",
    )
    ao_row = SimpleNamespace(
        tender_id=10001058064,
        dce_url="https://www.marchespublics.gov.ma/test",
        dce_status="none",
        dce_file_size=None,
        dce_last_error="old",
        dce_updated_at=None,
        ref_consultation="1058064",
        org_acronyme="g3h",
    )

    res_tender = MagicMock()
    res_tender.scalar_one_or_none.return_value = tender
    res_ao = MagicMock()
    res_ao.scalar_one_or_none.return_value = ao_row

    session = AsyncMock()
    session.execute.side_effect = [res_tender, res_ao]
    user = SimpleNamespace(email="admin@test.local", role="admin")
    upload = UploadFile(filename="dce_10001058064.zip", file=io.BytesIO(zip_bytes))

    with (
        patch("src.api.routes.attachments.schedule_background_attachment_extraction") as mock_sched,
        patch("src.ingestion.ao.dce_inbox.reclassify_ao_from_dce", new=AsyncMock()) as mock_reclass,
    ):
        payload = await attachments.upload_tender_attachment_archive(
            portal_id=10001058064,
            file=upload,
            session=session,
            user=user,
        )

    # Must NEVER block the HTTP upload response on synchronous Tesseract OCR/reclassify
    mock_reclass.assert_not_awaited()
    mock_sched.assert_called_once()
    assert mock_sched.call_args.kwargs.get("is_ao") is True
    assert ao_row.dce_status == "downloaded_cached"
    assert ao_row.dce_file_size == len(zip_bytes)
    assert ao_row.dce_last_error is None
    assert tender.attachment_available is True
    assert payload["available"] is True
    assert payload["file_count"] == 2
