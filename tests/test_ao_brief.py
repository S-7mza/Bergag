from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.api.auth import User, get_current_user
from src.api.main import app
from src.api.routes import ao_brief as ab
from src.database.session import get_db_session
from src.scraper.attachment_worker import ArchiveExtractionResult, ExtractedFile


class _FakeScalars:
    def __init__(self, items):
        self._items = items

    def all(self):
        return self._items


class _FakeResult:
    def __init__(self, scalar_obj=None, scalars_list=None):
        self._scalar_obj = scalar_obj
        self._scalars_list = scalars_list or []

    def scalar_one_or_none(self):
        return self._scalar_obj

    def scalars(self):
        return _FakeScalars(self._scalars_list)


class _FakeAsyncSession:
    def __init__(self, tender_obj=None, ao_detail_obj=None, buyer_obj=None, awards_list=None):
        self.tender_obj = tender_obj
        self.ao_detail_obj = ao_detail_obj
        self.buyer_obj = buyer_obj
        self.awards_list = awards_list or []

    async def execute(self, stmt):
        sql = str(stmt).lower()
        if "from ao_details" in sql:
            return _FakeResult(scalar_obj=self.ao_detail_obj)
        if "from buyers" in sql:
            return _FakeResult(scalar_obj=self.buyer_obj)
        if "from awards" in sql:
            return _FakeResult(scalars_list=self.awards_list)
        return _FakeResult(scalar_obj=self.tender_obj)


def test_classify_dce_file_priority():
    assert ab.classify_dce_file_priority("RC_1062292.pdf")[0] == 1
    assert ab.classify_dce_file_priority("BPDE_lots.xlsx")[0] == 2
    assert ab.classify_dce_file_priority("CPS_technique.pdf")[0] == 3
    assert ab.classify_dce_file_priority("Annexe_plan.pdf")[0] == 4


def test_ai_prompt_and_brief_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(ab, "ATTACHMENTS_CACHE_DIR", tmp_path / "attachments")
    monkeypatch.setattr(ab, "AO_BRIEFS_DIR", tmp_path / "briefs")

    zip_dir = tmp_path / "attachments"
    zip_dir.mkdir(parents=True, exist_ok=True)
    (zip_dir / "tender_10001062292.zip").write_bytes(b"PK\x03\x04dummy")

    fake_files = [
        ExtractedFile(filename="CPS.pdf", extension=".pdf", text="Délai d'exécution 60 jours. Garantie 24 mois."),
        ExtractedFile(filename="RC.pdf", extension=".pdf", text="Visite des lieux obligatoire le 10/12/2026. Caution 20 000 DH."),
        ExtractedFile(filename="BPDE.pdf", extension=".pdf", text="Poste 1: Switch L3 x 4 unités."),
    ]
    monkeypatch.setattr(
        ab.AttachmentWorker,
        "extract_from_zip_bytes",
        lambda self, b, archive_name="": ArchiveExtractionResult(
            archive_name=archive_name,
            file_count=3,
            files=fake_files,
            combined_text="",
            combined_tables=[],
        ),
    )

    fake_tender = SimpleNamespace(
        portal_id=10001062292,
        reference="AO-45/2026",
        title="Fourniture et installation d'équipements réseau",
        buyer_id="b1",
        deadline_at=datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
        execution_location="Rabat",
    )
    fake_ao_detail = SimpleNamespace(
        estimation_mad=Decimal("1000000.00"),
        caution_provisoire_mad=Decimal("20000.00"),
        procedure_type="AOO",
        attribution_mode="Moins-disant",
        visite_obligatoire=True,
        visite_date="2026-12-10",
        lots=[{"num": "1", "title": "Lot unique"}],
        references_requises=["2 attestations similaires"],
    )
    fake_buyer = SimpleNamespace(name_normalized="Ministère de la Santé", name_raw="MS")
    fake_award = SimpleNamespace(
        reference="AO-12/2025",
        winner_name="NETCORP SARL",
        amount_ttc=Decimal("850000.00"),
        published_at=datetime(2025, 11, 1, tzinfo=timezone.utc),
        title_raw="Matériel réseau",
    )
    fake_session = _FakeAsyncSession(
        tender_obj=fake_tender,
        ao_detail_obj=fake_ao_detail,
        buyer_obj=fake_buyer,
        awards_list=[fake_award],
    )

    async def _override_user():
        return User(
            id="1",
            email="admin@bergag.local",
            full_name="Admin",
            role="admin",
            title="Admin",
            avatar_color="#10b981",
            permissions=["*"],
        )

    async def _override_db():
        yield fake_session

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_db_session] = _override_db

    try:
        client = TestClient(app)

        # 1. Generate complete prompt
        res = client.get("/api/ao/10001062292/ai-prompt?max_chars=45000&include_radar=true")
        assert res.status_code == 200
        data = res.json()
        assert data["has_zip"] is True
        assert [f["filename"] for f in data["files_included"]] == ["RC.pdf", "BPDE.pdf", "CPS.pdf"]
        assert "AO-45/2026" in data["prompt"]
        assert "1,000,000.00 MAD TTC" in data["prompt"]
        assert "NETCORP SARL" in data["prompt"]
        assert "Visite des lieux obligatoire le 10/12/2026" in data["prompt"]
        assert "Délai d'exécution 60 jours" in data["prompt"]

        # 2. Invalid decision rejected
        bad = client.post("/api/ao/10001062292/ai-brief", json={"decision": "MAYBE", "summary": "x"})
        assert bad.status_code == 400

        # 3. Save & reload brief
        save_res = client.post(
            "/api/ao/10001062292/ai-brief",
            json={"decision": "GO", "summary": "## 1. Verdict Go / No-Go\n- GO recommandé"},
        )
        assert save_res.status_code == 200
        assert save_res.json()["decision"] == "GO"

        get_res = client.get("/api/ao/10001062292/ai-brief")
        assert get_res.status_code == 200
        loaded = get_res.json()
        assert loaded["decision"] == "GO"
        assert "GO recommandé" in loaded["summary"]
        assert loaded["updated_by"] == "admin@bergag.local"
    finally:
        app.dependency_overrides.clear()
