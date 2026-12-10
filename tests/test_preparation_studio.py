"""Tests for Interactive Bid Preparation Studio (Checklist, Sourcing, LinkedIn CVs, Docs)."""

import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from docx import Document
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from src.api.auth import create_session_token
from src.api.main import app
from src.database.session import get_db_session
from src.engine.bid_prep import (
    PREPARATIONS_FALLBACK_DIR,
    build_initial_preparation,
    build_linkedin_search_url,
    compute_readiness,
    merge_extracted_requirements,
    parse_json_payload,
)
from src.engine.doc_generator import (
    amount_to_french_words,
    generate_complete_bid_pack_zip,
)


def _fake_tender(portal_id: int = 999777, source_type: str = "bdc") -> SimpleNamespace:
    li = SimpleNamespace(
        item_order=1,
        designation="Switch Réseau PoE+ 24 ports",
        technical_specs="Layer 3, 370W, 4x SFP+ 10G",
        quantity=4,
        unit="U",
        tva_rate=20.0,
    )
    ao_det = (
        SimpleNamespace(
            caution_provisoire_mad=25000.0,
            visite_obligatoire=True,
            visite_date="15/12/2026 10:00",
            estimation_mad=800000.0,
            references_requises=["Attestation bonne exécution"],
            lots=[{"lot_num": 1, "title": "Lot Unique Réseau & Vidéosurveillance", "estimation_mad": 800000}],
        )
        if source_type == "ao"
        else None
    )
    return SimpleNamespace(
        portal_id=portal_id,
        source_type=source_type,
        reference=f"18/2026/{source_type.upper()}",
        title="Fourniture et installation réseau avec Ingénieur Réseau et Chef de Projet",
        buyer=SimpleNamespace(official_name="Ministère de Test", name_raw="Ministère de Test"),
        execution_location="Rabat",
        deadline_at=datetime.now(timezone.utc) + timedelta(days=5),
        portal_url="https://www.marchespublics.gov.ma",
        line_items=[li],
        ao_detail=ao_det,
    )


def test_alembic_009_revision_chain():
    src = Path("alembic/versions/009_tender_preparations.py").read_text(encoding="utf-8")
    assert 'revision: str = "009_tender_preparations"' in src
    assert 'down_revision: Union[str, None] = "008_zero_loss_ingestion"' in src
    assert len("009_tender_preparations") <= 32


def test_build_initial_preparation_and_readiness_bdc_and_ao():
    bdc_tender = _fake_tender(999771, "bdc")
    prep = build_initial_preparation(bdc_tender)
    assert prep["source_type"] == "bdc"
    assert len(prep["sourcing_items"]) == 1
    assert "google_morocco" in prep["sourcing_items"][0]["search_links"]
    assert len(prep["profiles_needed"]) >= 1
    assert "linkedin.com/search/results/people" in prep["profiles_needed"][0]["linkedin_query"]

    r_initial = compute_readiness(prep, {"raison_social": "Bergag SARL"})
    assert r_initial["is_ready_to_submit"] is False
    assert r_initial["blocking_count"] >= 1
    assert "ICE" in r_initial["missing_company_fields"]

    # Complete all steps, prices, and CVs -> 100% ready
    for c in prep["checklist"]:
        c["status"] = "done"
    for s in prep["sourcing_items"]:
        s["buy_price_ht"] = 4000.0
        s["margin_pct"] = 25.0
        s["source_mode"] = "quoted"
    for p in prep["profiles_needed"]:
        p["source_mode"] = "sourced"
        p["cv_ready"] = True

    r_ready = compute_readiness(
        prep,
        {"raison_social": "Bergag SARL", "ice": "001", "rc": "123", "cnss": "456", "patente": "789"},
    )
    assert r_ready["is_ready_to_submit"] is True
    assert r_ready["confidence_pct"] == 100
    assert r_ready["financials"]["total_sell_ht"] == 20000.0
    assert r_ready["financials"]["total_sell_ttc"] == 24000.0
    assert r_ready["exceeds_art91"] is False

    # AO specific checks
    ao_tender = _fake_tender(999772, "ao")
    prep_ao = build_initial_preparation(ao_tender, ao_tender.ao_detail)
    titles = " | ".join(c["title"] for c in prep_ao["checklist"])
    assert "Visite des lieux OBLIGATOIRE" in titles
    assert "Caution Provisoire" in titles
    assert "Acte d'Engagement" in titles


def test_parse_json_import_and_doc_pack_generation():
    tender = _fake_tender(999773, "ao")
    prep = build_initial_preparation(tender, tender.ao_detail)
    raw = """```json
    {
      "checklist": [{"category": "technique", "title": "Fournir certificat ISO 27001", "description": "Exigé Art. 8 RC", "blocking": true}],
      "sourcing_items": [{"designation": "Pare-feu Fortinet", "specs": "FG-100F", "unit": "U", "quantity": 2, "estimated_buy_price_ht": 18000, "sourcing_tip": "Disway Maroc"}],
      "profiles_needed": [{"role": "Expert Cybersécurité", "diploma": "Bac+5 + CISSP", "min_years": 5, "requirement": "Audit sécurité", "linkedin_keywords": "Cybersécurité CISSP Maroc"}],
      "equipment_needed": [{"name": "Analyseur de câblage Fluke", "specs": "Certifié Cat6A", "quantity": 1}]
    }
    ```"""
    parsed = parse_json_payload(raw)
    merged = merge_extracted_requirements(prep, parsed, location="Casablanca", mode="imported_json")
    assert any("ISO 27001" in c["title"] for c in merged["checklist"])
    assert any("Fortinet" in s["designation"] for s in merged["sourcing_items"])
    assert any("Cybersécurité" in p["role"] for p in merged["profiles_needed"])
    assert any("Fluke" in e["name"] for e in merged["equipment_needed"])

    company = {
        "raison_social": "Bergag Tech SARL",
        "nom": "Alami",
        "prenom": "Karim",
        "email": "contact@bergag.ma",
        "ice": "001234567000089",
        "rc": "458901",
        "rc_ville": "Casablanca",
        "cnss": "7788990",
        "patente": "34500112",
        "identifiant_fiscal": "15240099",
        "representant_qualite": "Gérant",
        "representant_cin": "BE123456",
        "capital_mad": "500 000 DH",
        "rib": "007780000123456789012345",
        "ville": "Casablanca",
    }
    zip_bytes = generate_complete_bid_pack_zip(tender, merged, company)
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = zf.namelist()
        assert len(names) == 12
        xlsx_name = next(n for n in names if "01_DEVIS_BORDEREAU" in n and n.endswith(".xlsx"))
        wb = load_workbook(io.BytesIO(zf.read(xlsx_name)))
        assert wb.active["A1"].value.startswith("ROYAUME DU MAROC")

        decl_name = next(n for n in names if "DECLARATION" in n)
        doc = Document(io.BytesIO(zf.read(decl_name)))
        full_text = "\n".join(p.text for p in doc.paragraphs)
        assert "Bergag Tech SARL" in full_text
        assert "458901" in full_text

    assert "VINGT-QUATRE MILLE DIRHAMS" in amount_to_french_words(24000)
    assert "linkedin.com/search/results/people" in build_linkedin_search_url("Chef de Projet", "Bac+5", "Rabat")


def test_preparation_studio_routes_end_to_end(monkeypatch):
    portal_id = 999777
    fallback_file = PREPARATIONS_FALLBACK_DIR / f"prep_{portal_id}.json"
    if fallback_file.exists():
        fallback_file.unlink()

    fake_t = _fake_tender(portal_id, "bdc")
    mock_res_t = MagicMock()
    mock_res_t.scalar_one_or_none.return_value = fake_t
    mock_res_prep = MagicMock()
    mock_res_prep.scalar_one_or_none.return_value = None

    mock_session = AsyncMock()

    async def _mock_execute(stmt, *args, **kwargs):
        sql_txt = str(stmt)
        if "FROM tenders" in sql_txt:
            return mock_res_t
        return mock_res_prep

    mock_session.execute = AsyncMock(side_effect=_mock_execute)
    app.dependency_overrides[get_db_session] = lambda: mock_session

    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}

    try:
        # 1. HTML page renders cleanly
        page_res = client.get(f"/dossier/{portal_id}/preparer")
        assert page_res.status_code == 200
        assert "dossierPrepPage" in page_res.text

        # 2. Initial GET auto-initializes preparation & readiness
        get_res = client.get(f"/api/dossier/{portal_id}/preparer", headers=headers)
        assert get_res.status_code == 200
        data = get_res.json()
        assert data["success"] is True
        prep = data["preparation"]
        assert len(prep["sourcing_items"]) == 1

        # 3. PUT updates buy price & marks checklist done
        for c in prep["checklist"]:
            c["status"] = "done"
        prep["sourcing_items"][0]["buy_price_ht"] = 5000.0
        prep["sourcing_items"][0]["margin_pct"] = 20.0
        prep["sourcing_items"][0]["source_mode"] = "quoted"

        put_res = client.put(f"/api/dossier/{portal_id}/preparer", json=prep, headers=headers)
        assert put_res.status_code == 200
        put_data = put_res.json()
        assert put_data["readiness"]["financials"]["total_sell_ht"] == 24000.0

        # 4. Download complete .zip pack
        zip_res = client.get(f"/api/dossier/{portal_id}/preparer/download/pack_zip", headers=headers)
        assert zip_res.status_code == 200
        assert zip_res.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(zip_res.content), "r") as zf:
            assert any(n.endswith(".xlsx") for n in zf.namelist())
            assert any(n.endswith(".docx") for n in zf.namelist())
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        if fallback_file.exists():
            fallback_file.unlink()


def test_sync_pricing_override_bidirectional_helpers():
    from src.engine.bid_prep import (
        sync_pricing_override_to_sourcing,
        sync_sourcing_to_pricing_override,
    )

    # 1. Zero-line AO/BDC: CostEstimator uses key "0", preparation has item_order=1
    single_item = [{"id": "item_1", "item_order": 1, "quantity": 1, "buy_price_ht": 0.0, "sell_price_ht": 0.0, "margin_pct": 25.0, "tva_rate": 20.0, "source_mode": "to_source"}]
    synced = sync_pricing_override_to_sourcing(
        single_item,
        {"line_costs_ht": {"0": 10000.0}, "target_margin_pct": 30.0, "tva_rate": 20.0},
    )
    assert synced[0]["buy_price_ht"] == 10000.0
    assert synced[0]["margin_pct"] == 30.0
    assert synced[0]["sell_price_ht"] == 13000.0
    assert synced[0]["source_mode"] == "quoted"
    assert single_item[0]["buy_price_ht"] == 0.0  # original not mutated

    # Reverse sync preserves "0" key for 0-line tenders
    meta = sync_sourcing_to_pricing_override(synced, {}, has_line_items=False)
    assert meta["pricing_override"]["line_costs_ht"] == {"0": 10000.0}
    assert meta["pricing_override"]["target_margin_pct"] == 30.0

    # 2. Multi-line BDC: keys "1", "2"
    multi = [
        {"id": "i1", "item_order": 1, "quantity": 2, "buy_price_ht": 0.0, "sell_price_ht": 0.0, "margin_pct": 25.0, "tva_rate": 20.0, "source_mode": "to_source"},
        {"id": "i2", "item_order": 2, "quantity": 5, "buy_price_ht": 0.0, "sell_price_ht": 0.0, "margin_pct": 25.0, "tva_rate": 20.0, "source_mode": "to_source"},
    ]
    synced_multi = sync_pricing_override_to_sourcing(
        multi,
        {"line_costs_ht": {"1": 1000.0, "2": 200.0}, "target_margin_pct": 20.0, "tva_rate": 20.0},
    )
    assert synced_multi[0]["buy_price_ht"] == 1000.0
    assert synced_multi[0]["sell_price_ht"] == 1200.0
    assert synced_multi[1]["buy_price_ht"] == 200.0
    assert synced_multi[1]["sell_price_ht"] == 240.0

    meta_multi = sync_sourcing_to_pricing_override(synced_multi, {}, has_line_items=True)
    assert meta_multi["pricing_override"]["line_costs_ht"] == {"1": 1000.0, "2": 200.0}


def test_annexe_a_pricing_reconciles_in_preparer_endpoint():
    portal_id = 999779
    fallback_file = PREPARATIONS_FALLBACK_DIR / f"prep_{portal_id}.json"
    if fallback_file.exists():
        fallback_file.unlink()

    tender = _fake_tender(portal_id, "ao")
    tender.line_items = []  # Simulate 0-line AO (key "0" in Annexe A)

    # Pre-seed fallback with Annexe A override ("0": 12000) and unsynced sourcing_items
    PREPARATIONS_FALLBACK_DIR.mkdir(parents=True, exist_ok=True)
    seed_prep = build_initial_preparation(tender, tender.ao_detail)
    seed_prep["analysis_meta"]["pricing_override"] = {
        "line_costs_ht": {"0": 12000.0},
        "logistics_cost_mad": 500.0,
        "target_margin_pct": 30.0,
        "tva_rate": 20.0,
    }
    fallback_file.write_text(json.dumps(seed_prep), encoding="utf-8")

    mock_session = AsyncMock()
    t_res = MagicMock()
    t_res.scalar_one_or_none.return_value = tender
    p_res = MagicMock()
    p_res.scalar_one_or_none.return_value = None

    async def _mock_execute(stmt, *args, **kwargs):
        if "FROM tenders" in str(stmt):
            return t_res
        return p_res

    mock_session.execute = AsyncMock(side_effect=_mock_execute)
    app.dependency_overrides[get_db_session] = lambda: mock_session
    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}

    try:
        # 1. GET /preparer heals sourcing_items from Annexe A pricing_override["0"]
        get_res = client.get(f"/api/dossier/{portal_id}/preparer", headers=headers)
        assert get_res.status_code == 200
        prep = get_res.json()["preparation"]
        assert prep["sourcing_items"][0]["buy_price_ht"] == 12000.0
        assert prep["sourcing_items"][0]["margin_pct"] == 30.0
        assert prep["sourcing_items"][0]["sell_price_ht"] == 15600.0
        assert prep["sourcing_items"][0]["source_mode"] == "quoted"

        # 2. PUT /preparer syncs edited buy_price_ht back to pricing_override["0"]
        prep["sourcing_items"][0]["buy_price_ht"] = 15000.0
        put_res = client.put(f"/api/dossier/{portal_id}/preparer", json=prep, headers=headers)
        assert put_res.status_code == 200
        saved_prep = put_res.json()["preparation"]
        assert saved_prep["analysis_meta"]["pricing_override"]["line_costs_ht"]["0"] == 15000.0
        assert saved_prep["analysis_meta"]["pricing_override"]["logistics_cost_mad"] == 500.0
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        if fallback_file.exists():
            fallback_file.unlink()
