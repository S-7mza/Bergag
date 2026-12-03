import io
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from src.api.auth import create_session_token
from src.api.main import app
from src.api.routes import ao_brief as ao_brief_mod
from src.database.session import get_db_session
from src.scraper.attachment_worker import ArchiveExtractionResult, ExtractedFile


def test_bdc_prioritizes_cps_over_rc_and_bpde():
    assert ao_brief_mod.classify_dce_file_priority("Cahier_des_charges_BDC.pdf", source_type="bdc") == (1, "CPS / Technique")
    assert ao_brief_mod.classify_dce_file_priority("BPDE_prix.xlsx", source_type="bdc") == (2, "BPDE / Prix")
    assert ao_brief_mod.classify_dce_file_priority("RC_consultation.pdf", source_type="bdc") == (3, "RC / Avis")


def test_bdc_ai_prompt_auto_fetches_zip_and_includes_cps_and_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(ao_brief_mod, "ATTACHMENTS_CACHE_DIR", tmp_path)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("CPS_Pesage_60T.pdf", b"%PDF-1.4 dummy")
    zip_bytes = buf.getvalue()

    now_utc = datetime.now(timezone.utc)
    fake_tender = SimpleNamespace(
        portal_id=417972,
        source_type="bdc",
        reference="BDC-417972/2026",
        title="Fourniture et installation d'un pont-bascule 60T",
        main_category="Fournitures",
        prestation_type="Pesage",
        execution_location="Casablanca",
        deadline_at=now_utc + timedelta(days=8),
        attachment_url="/bdc/entreprise/consultation/download/417972",
        attachment_available=False,
        buyer_id=None,
        buyer=SimpleNamespace(official_name="Commune Test"),
        line_items=[
            SimpleNamespace(
                item_order=1,
                designation="Pont-bascule 60T",
                technical_specs="Capteurs C3",
                unit="U",
                quantity=1,
                tva_rate=20,
                warranty_required="24 mois",
                extracted_brand=None,
            )
        ],
    )

    mock_res = MagicMock()
    mock_res.scalar_one_or_none.return_value = fake_tender
    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_res
    app.dependency_overrides[get_db_session] = lambda: mock_session

    fake_extract = ArchiveExtractionResult(
        archive_name="tender_417972.zip",
        file_count=1,
        files=[
            ExtractedFile(
                filename="CPS_Pesage_60T.pdf",
                extension=".pdf",
                text="ARTICLE 5 : Délai d'exécution 30 jours. Certification OIML R60 obligatoire. Garantie 24 mois.",
            )
        ],
        combined_text="",
        combined_tables=[],
    )

    mock_client = MagicMock()
    mock_client.download_binary = AsyncMock(return_value=zip_bytes)
    mock_client.close = AsyncMock()

    client = TestClient(app)
    try:
        token = create_session_token("info@basculemondial.com", "analyst")
        with patch("src.scraper.client.PortalHttpClient", return_value=mock_client), \
             patch.object(ao_brief_mod.AttachmentWorker, "extract_from_zip_bytes", return_value=fake_extract):
            res = client.get(
                "/api/tenders/417972/ai-prompt?profile_name=bascule_mondial&include_radar=false",
                headers={"Authorization": f"Bearer {token}"},
            )
        assert res.status_code == 200
        data = res.json()
        assert data["auto_fetched_zip"] is True
        assert data["has_zip"] is True
        assert data["cps_included"] is True
        assert "Certification OIML R60 obligatoire" in data["prompt"]
        assert "Les Bascules Mondial" in data["prompt"]
        assert "Audit CPS & Exigences Cachées" in data["prompt"]
    finally:
        app.dependency_overrides.pop(get_db_session, None)
