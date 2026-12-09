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
        source_type="ao",
        reference="AO-45/2026",
        title="Fourniture et installation d'équipements réseau",
        buyer_id="b1",
        buyer=SimpleNamespace(official_name="Ministère de la Santé"),
        line_items=[],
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
    fake_buyer = SimpleNamespace(official_name="Ministère de la Santé")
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


def test_bdc_ai_prompt_and_devis_brief(tmp_path, monkeypatch):
    monkeypatch.setattr(ab, "ATTACHMENTS_CACHE_DIR", tmp_path / "attachments")
    monkeypatch.setattr(ab, "AO_BRIEFS_DIR", tmp_path / "briefs")

    async def _fake_similarity(session, tender, min_similarity=20.0, limit=8):
        return {
            "price_estimation": {
                "sample_size": 4,
                "confidence": "Haute",
                "p25_mad": 120000.0,
                "median_mad": 145000.0,
                "weighted_avg_mad": 148000.0,
                "p75_mad": 170000.0,
            },
            "top_competitors": [{"name": "ATLAS TECH", "wins_count": 3, "avg_amount_mad": 142000.0}],
            "similar_awards": [
                {
                    "published_at": "2025-10-15T00:00:00Z",
                    "winner_name": "ATLAS TECH",
                    "amount_ttc": 140000.0,
                    "devis_received_count": 6,
                    "title_raw": "Switchs et caméras IP",
                }
            ],
        }

    monkeypatch.setattr(ab.AwardSimilarityEngine, "find_similar_awards", staticmethod(_fake_similarity))

    fake_buyer = SimpleNamespace(official_name="Commune de Tanger")
    fake_items = [
        SimpleNamespace(
            item_order=1,
            designation="Caméra IP dôme 4MP PoE",
            technical_specs="IR 30m IP67 IK10",
            unit="U",
            quantity=Decimal("10"),
            tva_rate=Decimal("20.00"),
            warranty_required="24 mois",
            extracted_brand="Hikvision",
        ),
        SimpleNamespace(
            item_order=2,
            designation="Installation et paramétrage NVR",
            technical_specs="Pose + câblage + recette",
            unit="Forfait",
            quantity=Decimal("1"),
            tva_rate=Decimal("20.00"),
            warranty_required="12 mois",
            extracted_brand=None,
        ),
    ]
    fake_tender = SimpleNamespace(
        portal_id=416955,
        source_type="bdc",
        reference="BDC-99/2026",
        title="Acquisition et installation de système vidéosurveillance",
        main_category="Fournitures",
        prestation_type="Équipements sécurité",
        buyer_id="b2",
        buyer=fake_buyer,
        line_items=fake_items,
        deadline_at=datetime(2026, 12, 12, 11, 0, tzinfo=timezone.utc),
        execution_location="Tanger",
    )
    fake_award = SimpleNamespace(
        reference="BDC-11/2025",
        winner_name="SECUMAROC",
        amount_ttc=Decimal("135000.00"),
        published_at=datetime(2025, 9, 10, tzinfo=timezone.utc),
        title_raw="Maintenance vidéosurveillance",
    )
    fake_session = _FakeAsyncSession(
        tender_obj=fake_tender,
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

        res = client.get(
            "/api/tenders/416955/ai-prompt?max_chars=12000&include_radar=true&target_margin_pct=28&tjm_mad=1800"
        )
        assert res.status_code == 200
        data = res.json()
        assert data["source_type"] == "bdc"
        assert "BDC-99/2026" in data["prompt"]
        assert "Caméra IP dôme 4MP PoE" in data["prompt"]
        assert "Marge nette cible = 28.0%" in data["prompt"]
        assert "1,800 MAD HT/jour" in data["prompt"]
        assert "ATLAS TECH" in data["prompt"]
        assert "145,000.00 MAD TTC" in data["prompt"]
        assert "Proposition de Devis Client Détaillé" in data["prompt"]

        save_res = client.post(
            "/api/tenders/416955/ai-brief",
            json={
                "decision": "STUDY",
                "summary": "## 3. Proposition de Devis Client Détaillé\n| N° | Désignation | Total TTC |\n|---:|---|---:|\n| 1 | Caméras | 48 000 |",
            },
        )
        assert save_res.status_code == 200
        assert save_res.json()["decision"] == "STUDY"

        get_res = client.get("/api/tenders/416955/ai-brief")
        assert get_res.status_code == 200
        assert "48 000" in get_res.json()["summary"]
    finally:
        app.dependency_overrides.clear()


def test_bdc_prompt_surfaces_scanned_pdf_competitor_winner_name_and_full_specs():
    long_specs = (
        "Le nom de domaine du site : enaagadir.ac.ma - CPU: 6 vcores (2.2 Ghz minimum, cache 16M) - "
        "RAM: 16 GB - Stockage: 100 GB SSD - Bande passante: minimum 400 Mbps - "
        "Traffic mensuel: illimité - Sauvegardes quotidiennes automatiques + SSL Wildcard."
    )
    tender = SimpleNamespace(
        portal_id=419715,
        reference="64/2026/ENAAGADIR",
        title="Achat et mise à jour des logiciels de gestion du site web de l'ENAA",
        main_category="Fournitures",
        prestation_type="Logiciels",
        execution_location="AGADIR IDA OU TANANE",
        deadline_at=datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc),
        line_items=[
            SimpleNamespace(
                item_order=1,
                designation="Achat et mise à jour des logiciels",
                technical_specs=long_specs,
                unit="Forfait",
                quantity=Decimal("1"),
                tva_rate=Decimal("20"),
                warranty_required="1 an",
                extracted_brand=None,
            )
        ],
    )
    similarity_data = {
        "price_estimation": {
            "sample_size": 10,
            "confidence": "Moyenne",
            "p25_mad": 10000.0,
            "median_mad": 36000.0,
            "weighted_avg_mad": 50000.0,
            "p75_mad": 65000.0,
        },
        "top_competitors": [
            {"winner_name": "OMNIDATA MAROC", "wins_count": 5, "avg_amount_mad": 69465.0},
        ],
        "similar_awards": [],
    }
    dce_bundle = {
        "has_zip": True,
        "files_included": [],
        "files_skipped": ["AVIS ACHAT 64-2026 ENAA.pdf (aucun texte extractible / scan)"],
        "sections": [],
    }
    prompt = ab.build_bdc_ai_prompt(
        tender=tender,
        buyer_name="ENAA AGADIR",
        radar_awards=[],
        similarity_data=similarity_data,
        dce_bundle=dce_bundle,
    )
    assert "OMNIDATA MAROC (5 gain(s)" in prompt
    assert "None (5 gain(s)" not in prompt
    assert "Traffic mensuel: illimité - Sauvegardes quotidiennes automatiques + SSL Wildcard." in prompt
    assert "AVIS ACHAT 64-2026 ENAA.pdf" in prompt
    assert "(Aucune pièce jointe .zip extraite" not in prompt


def test_additif_priority_and_smart_slicing_preserves_late_clauses():
    assert ab.classify_dce_file_priority("Additif_01_Rectificatif.pdf")[0] == 0
    assert ab.classify_dce_file_priority("RC_Consultation.pdf")[0] == 1
    assert ab.classify_dce_file_priority("BPDE_Detail.xlsx")[0] == 2

    filler = "Description générale du contexte administratif. " * 120
    late_clauses = "\nArticle 14 : Cautionnement provisoire fixé à 15 000 DH. Qualification minimale S3 exigée.\n"
    full_text = filler + late_clauses
    sliced, truncated = ab._smart_slice_procurement_text(full_text, slice_limit=2200)
    assert truncated is True
    assert len(sliced) <= 2340
    assert "Cautionnement provisoire" in sliced
    assert "Extraits ciblés des clauses clés" in sliced

    tender_ao = SimpleNamespace(
        portal_id=1000199999,
        reference="AO-99/2026",
        title="Développement d'une plateforme IA et portail web",
        category="Services",
        execution_location="Rabat",
        deadline_at=datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
    )
    ao_detail = SimpleNamespace(
        estimation_mad=Decimal("900000"),
        caution_provisoire_mad=Decimal("18000"),
        procedure_type="AOO",
        attribution_mode="Moins-disant",
        visite_obligatoire=True,
        visite_date="15/12/2026",
        lots=[],
        references_requises=["Qualification S3"],
    )
    bundle = {
        "has_zip": True,
        "files_included": ["Additif_01.pdf (Additif / Rectificatif)", "CPS.pdf (CPS)"],
        "files_skipped": ["Plan_Scan.pdf (aucun texte extractible / scan)"],
        "files_manifest": [
            "- Additif_01.pdf [Additif / Rectificatif] -> analysé (~450 car.)",
            "- Plan_Scan.pdf [CPS / Annexe] -> NON LISIBLE (scan sans texte)",
        ],
        "sections": ["[Additif_01.pdf]\nReport de remise des plis au 22/12/2026."],
    }
    prompt = ab.build_ao_ai_prompt(
        tender=tender_ao,
        ao_detail=ao_detail,
        buyer_name="Agence Test",
        radar_awards=[],
        dce_bundle=bundle,
        profile=SimpleNamespace(name="Bergag", domain="Logiciels & IA", specialties=["FastAPI", "IA"], location="Rabat"),
        similarity_data={
            "price_estimation": {
                "sample_size": 4,
                "unpriced_matched_count": 1,
                "confidence": "Moyenne",
                "p25_mad": 500000.0,
                "median_mad": 750000.0,
                "weighted_avg_mad": 720000.0,
                "p75_mad": 880000.0,
            },
            "top_competitors": [{"winner_name": "DEV MAROC", "wins_count": 2, "priced_wins_count": 2, "avg_amount_mad": 740000.0}],
            "similar_awards": [],
        },
        buyer_dossier={
            "found": True,
            "total_ao_count": 5,
            "lignes_budgetaires": [{"ligne_label": "Développement IT", "total_spent_mad": 180000.0, "remaining_mad": 320000.0, "exhaustion_pct": 36.0, "competition_verdict": "open", "distinct_winners_count": 4, "bdc_count": 2}],
            "matching_ligne_label": "Développement IT",
            "ao_concentration": {"distinct_winners_count": 4, "competition_verdict": "competitive"},
        },
        cps_findings=SimpleNamespace(
            blocking_alerts=["Caution provisoire exigée : 18 000 DH"],
            unreadable_files=["Plan_Scan.pdf [CPS]"],
        ),
        pricing_data={"base_cost_ht": 600000.0, "recommended_bid_ttc": 864000.0},
    )
    assert "Corridor prix" in prompt or "Corridor marché" in prompt or "Médiane 750,000 MAD" in prompt
    assert "Décret 2-22-431" in prompt
    assert "Bergag" in prompt
    assert "Plan_Scan.pdf" in prompt


def test_multi_file_cps_extractor_surfaces_additif_and_scanned_pdfs(tmp_path):
    import zipfile
    from src.engine.cps_extractor import CPSDeterministicExtractor

    zip_path = tmp_path / "tender_999888.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Additif_01.txt", "Additif: visite des lieux obligatoire et retenue de garantie 7%.")
        zf.writestr("RC_Reglement.txt", "Chiffre d'affaires annuel minimal: 1 000 000 DH. Echantillon obligatoire.")
        zf.writestr("Scan_Non_OCR.pdf", b"%PDF-1.4\n%%EOF\n")

    findings = CPSDeterministicExtractor.extract_multi_file_findings(
        {"portal_id": 999888, "title": "Fourniture serveurs", "line_items": []},
        zip_path=zip_path,
    )
    assert findings.has_additif is True
    assert any("Additif" in f for f in findings.files_analyzed)
    assert any("Scan_Non_OCR.pdf" in u for u in findings.unreadable_files)
    alerts_blob = " | ".join(findings.blocking_alerts)
    assert "Retenue de garantie" in alerts_blob
    assert "Chiffre d'Affaires" in alerts_blob
    assert "Échantillon" in alerts_blob
