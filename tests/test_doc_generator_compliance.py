"""Compliance tests for Moroccan Public Procurement Document Generator (Décret 2-22-431)."""

import io
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from docx import Document
from openpyxl import load_workbook


def _sample_tender(portal_id: int = 888101, source_type: str = "ao", mixed_tva: bool = False):
    items = [
        SimpleNamespace(
            item_order=1,
            designation="Serveur Rack 2U",
            technical_specs="2x Xeon, 128 Go RAM",
            quantity=2,
            unit="U",
            tva_rate=20.0,
        ),
        SimpleNamespace(
            item_order=2,
            designation="Prestation d'installation & formation",
            technical_specs="Sur site Rabat",
            quantity=1,
            unit="Forfait",
            tva_rate=10.0 if mixed_tva else 20.0,
        ),
    ]
    ao_detail = (
        SimpleNamespace(
            caution_provisoire_mad=15000.0,
            visite_obligatoire=False,
            visite_date=None,
            estimation_mad=120000.0,
            references_requises=["Attestation bonne exécution"],
            lots=[{"lot_num": 1, "title": "Lot Unique Infrastructure", "estimation_mad": 120000.0}],
            procedure_type="AOO",
            attribution_mode="Offre économiquement la plus avantageuse",
        )
        if source_type == "ao"
        else None
    )
    return SimpleNamespace(
        portal_id=portal_id,
        source_type=source_type,
        reference=f"42/2026/{source_type.upper()}",
        title="Acquisition et déploiement infrastructure serveur",
        buyer=SimpleNamespace(official_name="Agence Nationale Test", name_raw="Agence Test"),
        execution_location="Rabat",
        deadline_at=datetime.now(timezone.utc) + timedelta(days=7),
        portal_url="https://www.marchespublics.gov.ma",
        line_items=items,
        ao_detail=ao_detail,
    )


def _sample_company():
    return {
        "raison_social": "Atlas Solutions SARL",
        "nom": "Bennani",
        "prenom": "Youssef",
        "email": "y.bennani@atlas.ma",
        "tel": "0522001122",
        "adresse": "12 Bd Zerktouni",
        "cp": "20000",
        "ville": "Casablanca",
        "ice": "001122334455667",
        "rc": "123456",
        "rc_ville": "Casablanca",
        "cnss": "9988776",
        "patente": "44556677",
        "identifiant_fiscal": "55443322",
        "representant_qualite": "Gérant",
        "representant_cin": "BK112233",
        "capital_mad": "1 000 000 DH",
        "rib": "007780000123456789012345",
    }


def test_a1_a2_logistics_pro_rata_and_mixed_tva_parity():
    from src.engine.bid_prep import build_initial_preparation, normalize_financials
    from src.engine.doc_generator import generate_acte_engagement_docx, generate_devis_docx

    tender = _sample_tender(mixed_tva=True)
    prep = build_initial_preparation(tender, tender.ao_detail)
    prep["sourcing_items"][0]["buy_price_ht"] = 20000.0
    prep["sourcing_items"][0]["margin_pct"] = 20.0
    prep["sourcing_items"][1]["buy_price_ht"] = 10000.0
    prep["sourcing_items"][1]["margin_pct"] = 20.0
    # Base sell HT = 2*24000 + 1*12000 = 60,000 HT; add 2,500 DH logistics -> +3,000 sell HT
    prep["analysis_meta"]["pricing_override"] = {
        "logistics_cost_mad": 2500.0,
        "target_margin_pct": 20.0,
    }

    fin = normalize_financials(prep["sourcing_items"], analysis_meta=prep["analysis_meta"])
    assert fin["logistics_cost_mad"] == 2500.0
    assert fin["total_sell_ht"] > 60000.0
    assert len(fin["tva_breakdown"]) == 2
    assert sum(Decimal(str(r["tva_mad"])) for r in fin["tva_breakdown"]) == Decimal(str(fin["total_tva_mad"]))

    devis_bytes = generate_devis_docx(tender, prep, _sample_company())
    acte_bytes = generate_acte_engagement_docx(tender, prep, _sample_company())
    devis_txt = "\n".join(p.text for p in Document(io.BytesIO(devis_bytes)).paragraphs)
    acte_txt = "\n".join(p.text for p in Document(io.BytesIO(acte_bytes)).paragraphs)
    # Formatted in French style (space thousands, comma decimal) and matching total HT
    expected_ht = f"{fin['total_sell_ht']:,.2f}".replace(",", " ").replace(".", ",")
    assert expected_ht in devis_txt
    assert expected_ht in acte_txt


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        (0, "ZÉRO DIRHAM"),
        (0.50, "ZÉRO DIRHAM ET CINQUANTE CENTIMES"),
        (80, "QUATRE-VINGTS DIRHAMS"),
        (81, "QUATRE-VINGT-UN DIRHAMS"),
        (100, "CENT DIRHAMS"),
        (80_000, "QUATRE-VINGT MILLE DIRHAMS"),
        (200_000, "DEUX CENT MILLE DIRHAMS"),
        (1_000, "MILLE DIRHAMS"),
        (1_000_000, "UN MILLION DE DIRHAMS"),
        (2_000_000, "DEUX MILLIONS DE DIRHAMS"),
        (1_000_000_000, "UN MILLIARD DE DIRHAMS"),
        (120_000.50, "CENT VINGT MILLE DIRHAMS ET CINQUANTE CENTIMES"),
    ],
)
def test_a3_amount_to_french_words_edge_cases(amount, expected):
    from src.engine.doc_generator import amount_to_french_words

    assert amount_to_french_words(amount) == expected


def test_a4_cross_document_validator_blocks_mismatch():
    from src.engine.bid_prep import build_initial_preparation
    from src.engine.money import validate_bid_pack_consistency

    tender = _sample_tender()
    prep = build_initial_preparation(tender, tender.ao_detail)
    prep["sourcing_items"][0]["buy_price_ht"] = 10000.0
    prep["sourcing_items"][1]["buy_price_ht"] = 5000.0

    # Valid case passes
    report = validate_bid_pack_consistency(tender, prep, _sample_company())
    assert report["valid"] is True

    # Mismatched snapshot / tampered doc total triggers consistency error
    with pytest.raises(ValueError, match="incohérence|mismatch"):
        validate_bid_pack_consistency(
            tender,
            prep,
            _sample_company(),
            doc_totals_override={"acte_docx": {"total_sell_ttc": Decimal("999999.00")}},
        )


def test_b5_to_b8_confidentiality_metadata_and_zip_zones():
    import zipfile
    from src.engine.bid_prep import build_initial_preparation
    from src.engine.doc_generator import (
        generate_complete_bid_pack_zip,
        generate_devis_xlsx,
        generate_dossier_technique_docx,
    )

    tender = _sample_tender()
    prep = build_initial_preparation(tender, tender.ao_detail)
    prep["sourcing_items"][0]["buy_price_ht"] = 77665.0
    prep["sourcing_items"][0]["margin_pct"] = 33.0
    prep["sourcing_items"][0]["supplier_name"] = "SecretGrossisteSARL"
    prep["sourcing_items"][0]["notes"] = "CONFIDENTIEL marge 33% chez Derb Ghallef"
    prep["sourcing_items"][0]["client_spec"] = "Dell PowerEdge R750xs"
    prep["profiles_needed"] = [{
        "id": "cv1",
        "role": "Ingénieur Systèmes",
        "diploma": "Bac+5",
        "min_years": 4,
        "requirement": "VMware",
        "source_mode": "freelance_to_find",
        "candidate_name": "",
        "cv_ready": False,
    }]
    prep["equipment_needed"] = [{
        "id": "eq1",
        "name": "Testeur Fluke",
        "specs": "Cat6A",
        "quantity": 1,
        "source_mode": "rent_or_buy",
        "supplier_name": "LoueurSecretXYZ",
    }]

    # B.5: Portal XLSX must not contain buy prices, margins, hidden sheets, or defined names
    portal_xlsx = generate_devis_xlsx(tender, prep, _sample_company())
    wb = load_workbook(io.BytesIO(portal_xlsx))
    assert len(wb.sheetnames) == 1
    assert len(wb.defined_names) == 0
    ws_text = " ".join(
        str(cell.value or "")
        for row in wb.active.iter_rows()
        for cell in row
    )
    assert "77665" not in ws_text
    assert "SecretGrossisteSARL" not in ws_text
    assert "Marge" not in ws_text
    assert "Achat" not in ws_text
    assert "openpyxl" not in (wb.properties.creator or "").lower()

    # B.6 + B.7: technique_docx must not leak internal notes, supplier names, or [À désigner]
    tech_bytes = generate_dossier_technique_docx(tender, prep, _sample_company())
    tech_doc = Document(io.BytesIO(tech_bytes))
    tech_text = "\n".join(
        [p.text for p in tech_doc.paragraphs]
        + [c.text for t in tech_doc.tables for r in t.rows for c in r.cells]
    )
    assert "CONFIDENTIEL" not in tech_text
    assert "Derb Ghallef" not in tech_text
    assert "LoueurSecretXYZ" not in tech_text
    assert "[À désigner]" not in tech_text
    assert "À finaliser" not in tech_text
    assert "En cours" not in tech_text
    assert "Dell PowerEdge R750xs" in tech_text
    assert "python-docx" not in (tech_doc.core_properties.author or "").lower()

    # B.8: ZIP partitioned into 3 trust zones
    zip_bytes = generate_complete_bid_pack_zip(tender, prep, _sample_company())
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = zf.namelist()
        portal_files = [n for n in names if n.startswith("01_A_SOUMETTRE_PORTAIL/")]
        internal_files = [n for n in names if n.startswith("02_INTERNE/")]
        supplier_files = [n for n in names if n.startswith("03_FOURNISSEURS/")]
        assert len(portal_files) >= 4
        assert any("Calcul_Interne" in n and n.endswith(".xlsx") for n in internal_files)
        assert any("CHECKLIST" in n for n in internal_files)
        assert len(supplier_files) == 1
        assert all(
            n.startswith(("01_A_SOUMETTRE_PORTAIL/", "02_INTERNE/", "03_FOURNISSEURS/"))
            for n in names
        )


def test_c9_c10_required_fields_final_gate_and_profile_fields():
    from fastapi.testclient import TestClient
    from src.api.auth import User, get_current_user
    from src.api.main import app
    from src.api.routes.company_profile import CompanyProfilePayload
    from src.engine.bid_prep import build_initial_preparation, compute_readiness, validate_document_fields
    from src.engine.doc_generator import generate_acte_engagement_docx

    # C.10: New Moroccan procurement profile fields on CompanyProfilePayload
    prof = CompanyProfilePayload()
    for field_name in ("forme_juridique", "banque_nom", "banque_agence", "statut_concurrent", "participation_mode"):
        assert hasattr(prof, field_name), f"Missing field {field_name}"

    tender = _sample_tender()
    prep = build_initial_preparation(tender, tender.ao_detail)
    prep["sourcing_items"][0]["sell_price_ht"] = 1000.0
    prep["sourcing_items"][1]["sell_price_ht"] = 500.0

    # C.9: Partial company (missing RIB, CIN, capital, IF, nom, prenom, adresse, ville)
    partial_company = {
        "raison_social": "Bergag SARL",
        "ice": "001",
        "rc": "123",
        "cnss": "456",
        "patente": "789",
    }
    readiness = compute_readiness(prep, partial_company)
    assert "per_doc_missing" in readiness
    assert "RIB" in readiness["per_doc_missing"]["acte_docx"]["blocking"]
    assert "CIN représentant" in readiness["per_doc_missing"]["declaration_docx"]["blocking"]

    check = validate_document_fields("acte_docx", partial_company, prep)
    assert not check["ok"]
    assert "RIB" in check["blocking"]

    # final=False produces a watermarked BROUILLON
    draft_bytes = generate_acte_engagement_docx(tender, prep, partial_company, final=False)
    draft_doc = Document(io.BytesIO(draft_bytes))
    draft_all_text = "\n".join(
        [p.text for p in draft_doc.paragraphs]
        + [p.text for s in draft_doc.sections for p in s.header.paragraphs]
    )
    assert "BROUILLON" in draft_all_text

    # final=True blocks when required legal fields or prices are missing
    with pytest.raises(ValueError, match="RIB"):
        generate_acte_engagement_docx(tender, prep, partial_company, final=True)

    # final=True succeeds with complete company & removes BROUILLON + [À COMPLÉTER]
    full_comp = _sample_company()
    full_comp.update({"forme_juridique": "SARL", "banque_nom": "Attijariwafa Bank", "banque_agence": "Zerktouni"})
    final_bytes = generate_acte_engagement_docx(tender, prep, full_comp, final=True)
    final_doc = Document(io.BytesIO(final_bytes))
    final_all_text = "\n".join(
        [p.text for p in final_doc.paragraphs]
        + [p.text for s in final_doc.sections for p in s.header.paragraphs]
    )
    assert "BROUILLON" not in final_all_text
    assert "[À COMPLÉTER]" not in final_all_text

    # API route ?final=true returns HTTP 422 when company fields are missing
    from unittest.mock import patch, MagicMock, AsyncMock
    from src.api.auth import create_session_token
    from src.database.session import get_db_session

    mock_session = MagicMock()
    mock_result_tender = MagicMock()
    mock_result_tender.scalar_one_or_none.return_value = tender
    mock_result_prep = MagicMock()
    mock_result_prep.scalar_one_or_none.return_value = None

    async def _mock_execute(stmt, *args, **kwargs):
        sql_txt = str(stmt)
        if "FROM tenders" in sql_txt:
            return mock_result_tender
        return mock_result_prep

    mock_session.execute = AsyncMock(side_effect=_mock_execute)
    mock_session.commit = AsyncMock()
    mock_session.refresh = AsyncMock()

    app.dependency_overrides[get_db_session] = lambda: mock_session
    token = create_session_token("admin@bergag.ma", "admin")
    try:
        with patch("src.api.routes.preparation.load_company_profile", return_value=partial_company):
            client = TestClient(app)
            resp = client.get(
                f"/api/dossier/{tender.portal_id}/preparer/download/acte_docx?final=true",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 422
    finally:
        app.dependency_overrides.clear()


def test_d11_to_d13_mode_allotted_declaration_models_and_checklist_stages(tmp_path):
    import zipfile
    from src.engine.bid_prep import (
        build_initial_preparation,
        detect_dce_models_in_zip,
        get_consultation_mode,
    )
    from src.engine.doc_generator import (
        generate_acte_engagement_docx,
        generate_complete_bid_pack_zip,
        generate_declaration_honneur_docx,
        generate_devis_docx,
    )

    comp = _sample_company()

    # D.11a: BDC mode must NOT print AO CPS/RC/BPDE boilerplate on devis/declaration
    bdc_tender = _sample_tender(portal_id=888201, source_type="bdc")
    bdc_prep = build_initial_preparation(bdc_tender)
    bdc_prep["sourcing_items"][0]["sell_price_ht"] = 1000.0
    bdc_prep["sourcing_items"][1]["sell_price_ht"] = 500.0
    mode_bdc = get_consultation_mode(bdc_tender, bdc_prep)
    assert mode_bdc["mode"] == "bdc"
    assert mode_bdc["allotted"] is False

    bdc_devis = Document(io.BytesIO(generate_devis_docx(bdc_tender, bdc_prep, comp)))
    bdc_devis_txt = "\n".join(p.text for p in bdc_devis.paragraphs)
    assert "bon de commande" in bdc_devis_txt.lower() or "article 91" in bdc_devis_txt.lower()
    assert "CPS / RC / BPDE" not in bdc_devis_txt

    # D.11b: Multi-lot AO generates per-lot Acte d'Engagement & Devis in ZIP
    ao_multi = _sample_tender(portal_id=888202, source_type="ao")
    ao_multi.ao_detail.lots = [
        {"lot_num": 1, "title": "Lot 1 Matériel Serveur", "estimation_mad": 80000.0},
        {"lot_num": 2, "title": "Lot 2 Installation & Formation", "estimation_mad": 40000.0},
    ]
    prep_multi = build_initial_preparation(ao_multi, ao_multi.ao_detail)
    prep_multi["sourcing_items"][0]["lot_num"] = 1
    prep_multi["sourcing_items"][0]["sell_price_ht"] = 1000.0
    prep_multi["sourcing_items"][1]["lot_num"] = 2
    prep_multi["sourcing_items"][1]["sell_price_ht"] = 500.0
    mode_ao = get_consultation_mode(ao_multi, prep_multi)
    assert mode_ao["mode"] == "ao"
    assert mode_ao["allotted"] is True

    pack_multi = generate_complete_bid_pack_zip(ao_multi, prep_multi, comp)
    with zipfile.ZipFile(io.BytesIO(pack_multi), "r") as zf:
        names = zf.namelist()
        assert any("Lot_1_ACTE_ENGAGEMENT" in n for n in names)
        assert any("Lot_2_ACTE_ENGAGEMENT" in n for n in names)
        assert any("Lot_1_DEVIS_OFFICIEL" in n for n in names)
        assert any("Lot_2_DEVIS_OFFICIEL" in n for n in names)

    # D.12: Declaration cites Art. 29 + Art. 152 + anti-corruption + DCE buyer template detection (P1)
    dce_zip_path = tmp_path / "dce_888202.zip"
    with zipfile.ZipFile(dce_zip_path, "w") as dz:
        dz.writestr("RC_Consultation.pdf", b"%PDF-1.4")
        dz.writestr("Modele_Acte_Engagement_Acheteur.docx", b"PK")
        dz.writestr("Annexe_Declaration_Honneur_9_1.docx", b"PK")
    detected = detect_dce_models_in_zip(dce_zip_path)
    assert "acte" in detected and "declaration" in detected
    assert detected["acte"] == "Modele_Acte_Engagement_Acheteur.docx"

    prep_multi["analysis_meta"] = {**(prep_multi.get("analysis_meta") or {}), "dce_models": detected}
    comp_grp = {**comp, "participation_mode": "groupement", "statut_concurrent": "pme"}
    decl_doc = Document(io.BytesIO(generate_declaration_honneur_docx(ao_multi, prep_multi, comp_grp)))
    decl_txt = "\n".join(p.text for p in decl_doc.paragraphs)
    assert "article 29" in decl_txt.lower()
    assert "152" in decl_txt
    assert "conflit d'intérêts" in decl_txt.lower() or "corruption" in decl_txt.lower()
    assert "Annexe_Declaration_Honneur_9_1.docx" in decl_txt
    assert "groupement" in decl_txt.lower()

    acte_doc = Document(io.BytesIO(generate_acte_engagement_docx(ao_multi, prep_multi, comp)))
    acte_txt = "\n".join(p.text for p in acte_doc.paragraphs)
    assert "Modele_Acte_Engagement_Acheteur.docx" in acte_txt

    # D.13: Checklist stages (remise vs caution_art24 vs attributaire_art43) + user notes exported
    stages = {c.get("stage") for c in prep_multi["checklist"]}
    assert "remise" in stages
    assert "caution_art24" in stages
    assert "attributaire_art43" in stages
    for c in prep_multi["checklist"]:
        if c.get("stage") == "attributaire_art43":
            c["notes"] = "CNSS valable jusqu'au 30/09/2026"
            break
    pack_notes = generate_complete_bid_pack_zip(ao_multi, prep_multi, comp)
    with zipfile.ZipFile(io.BytesIO(pack_notes), "r") as zf:
        chk_md = zf.read(f"02_INTERNE/00_CHECKLIST_DOSSIER_{ao_multi.portal_id}.md").decode("utf-8")
        assert "Art. 43" in chk_md or "ATTRIBUTAIRE" in chk_md.upper()
        assert "CNSS valable jusqu'au 30/09/2026" in chk_md


def test_e14_e15_portal_pdf_size_check_esign_and_arabic_warning():
    import zipfile
    from src.engine.bid_prep import build_initial_preparation, compute_readiness, detect_rc_language_requirement
    from src.engine.doc_generator import (
        PORTAL_MAX_FILE_MB,
        generate_complete_bid_pack_zip,
        generate_portal_pdf,
        validate_portal_file_size,
    )

    tender = _sample_tender(portal_id=888301, source_type="ao")
    prep = build_initial_preparation(tender, tender.ao_detail)
    prep["sourcing_items"][0]["sell_price_ht"] = 1000.0
    prep["sourcing_items"][1]["sell_price_ht"] = 500.0
    comp = _sample_company()

    # E.14: Generate A4 PDFs via ReportLab for all portal docs
    for kind in ("devis", "declaration", "acte", "technique"):
        pdf_bytes = generate_portal_pdf(kind, tender, prep, comp, final=False)
        assert pdf_bytes.startswith(b"%PDF-1.")
        assert len(pdf_bytes) > 1000

    # Size check blocks oversized file
    assert PORTAL_MAX_FILE_MB > 0
    oversized = b"x" * ((PORTAL_MAX_FILE_MB + 1) * 1024 * 1024)
    with pytest.raises(ValueError, match="Mo"):
        validate_portal_file_size(oversized, "Test.pdf")

    # Pack ZIP includes PDFs in 01_A_SOUMETTRE_PORTAIL and Barid eSign reminder in checklist
    zbytes = generate_complete_bid_pack_zip(tender, prep, comp)
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        portal_pdfs = [n for n in zf.namelist() if n.startswith("01_A_SOUMETTRE_PORTAIL/") and n.endswith(".pdf")]
        assert len(portal_pdfs) >= 4
        chk_md = zf.read(f"02_INTERNE/00_CHECKLIST_DOSSIER_{tender.portal_id}.md").decode("utf-8")
        assert "Barid eSign" in chk_md or "PAdES" in chk_md

    # E.15: Arabic / bilingual RC detection
    assert detect_rc_language_requirement(tender, prep) is None
    prep["analysis_meta"]["rc_language_hint"] = "Offres à rédiger en langue arabe ou bilingue"
    warn = detect_rc_language_requirement(tender, prep)
    assert warn is not None and "arabe" in warn.lower()
    readiness = compute_readiness(prep, comp)
    assert readiness["language_warning"] == warn

    # Also detect raw Arabic script characters
    prep_ar = build_initial_preparation(tender, tender.ao_detail, dce_text_blob="دفتر الشروط الخاصة بالعربية")
    assert detect_rc_language_requirement(tender, prep_ar, "دفتر الشروط الخاصة بالعربية") is not None


def test_f16_g17_h18_cps_matrix_rfq_and_traceability_snapshot():
    from fastapi.testclient import TestClient
    from unittest.mock import AsyncMock, MagicMock, patch
    from src.api.auth import create_session_token
    from src.api.main import app
    from src.database.session import get_db_session
    from src.engine.bid_prep import (
        GENERATOR_VERSION,
        build_initial_preparation,
        record_generation_snapshot,
    )
    from src.engine.doc_generator import (
        generate_dossier_technique_docx,
        generate_rfq_fournisseur_docx,
    )

    tender = _sample_tender(portal_id=888401, source_type="ao")
    prep = build_initial_preparation(tender, tender.ao_detail)
    prep["sourcing_items"][0]["buy_price_ht"] = 5000.0
    prep["sourcing_items"][0]["sell_price_ht"] = 6500.0
    prep["sourcing_items"][0]["client_spec"] = "Dell PowerEdge R750xs certifié"
    prep["sourcing_items"][0]["proposed_brand"] = "Dell"
    prep["sourcing_items"][0]["proof_doc"] = "Datasheet constructeur + ISO 9001"
    prep["sourcing_items"][1]["sell_price_ht"] = 1000.0
    comp = _sample_company()

    # F.16a: CPS Compliance Matrix + NO unrequested References/Methodology/SAV sections
    tech_minimal = Document(io.BytesIO(generate_dossier_technique_docx(tender, prep, comp)))
    tech_min_txt = "\n".join(
        [p.text for p in tech_minimal.paragraphs]
        + [c.text for t in tech_minimal.tables for r in t.rows for c in r.cells]
    )
    assert "Exigence CPS" in tech_min_txt
    assert "Solution proposée" in tech_min_txt
    assert "Justificatif" in tech_min_txt
    assert "Datasheet constructeur + ISO 9001" in tech_min_txt
    assert "Références & Attestations" not in tech_min_txt
    assert "Service Après-Vente" not in tech_min_txt

    # F.16b: RC-requested references/methodology/SAV render strictly from user-entered data
    prep["analysis_meta"].update({
        "rc_requests_references": True,
        "rc_requests_methodology": True,
        "rc_requests_sav": True,
        "company_references": [{
            "client": "Client Réel ONCF",
            "object": "Déploiement cluster",
            "year": "2025",
            "amount": "450 000 DH",
            "proof": "Attestation n° 2025-88 jointe",
        }],
        "methodology_note": "Déploiement en 3 phases avec recette sur site.",
        "sav_note": "Garantie 36 mois J+1 sur site Rabat.",
    })
    tech_full = Document(io.BytesIO(generate_dossier_technique_docx(tender, prep, comp)))
    tech_full_txt = "\n".join(
        [p.text for p in tech_full.paragraphs]
        + [c.text for t in tech_full.tables for r in t.rows for c in r.cells]
    )
    assert "Client Réel ONCF" in tech_full_txt
    assert "Attestation n° 2025-88 jointe" in tech_full_txt
    assert "Déploiement en 3 phases" in tech_full_txt
    assert "Garantie 36 mois J+1" in tech_full_txt

    # G.17: Supplier RFQ has deadline, response columns (Franco, Garantie, Marque/Réf), and NEVER buyer name
    rfq_bytes = generate_rfq_fournisseur_docx(tender, prep, comp)
    rfq_doc = Document(io.BytesIO(rfq_bytes))
    rfq_txt = "\n".join(
        [p.text for p in rfq_doc.paragraphs]
        + [c.text for t in rfq_doc.tables for r in t.rows for c in r.cells]
    )
    assert "Agence Nationale Test" not in rfq_txt
    assert "Agence Test" not in rfq_txt
    assert "Franco" in rfq_txt
    assert "Garantie" in rfq_txt
    assert "Date limite" in rfq_txt or "réponse" in rfq_txt.lower()

    # H.18: Immutable traceability snapshot + persisted on download route
    snap1 = record_generation_snapshot(prep, "devis_docx", tender, comp, b"payload-bytes", final=True)
    assert snap1["generator_version"] == GENERATOR_VERSION
    assert len(snap1["input_hash"]) == 64
    assert len(snap1["output_sha256"]) == 64
    assert prep["analysis_meta"]["generation_history"][-1]["output_sha256"] == snap1["output_sha256"]

    # Deterministic input hash when inputs do not change
    snap2 = record_generation_snapshot(prep, "devis_docx", tender, comp, b"payload-bytes", final=True)
    assert snap1["input_hash"] == snap2["input_hash"]

    # API download stores snapshot via _persist_preparation
    mock_session = MagicMock()
    mock_result_tender = MagicMock()
    mock_result_tender.scalar_one_or_none.return_value = tender
    mock_result_prep = MagicMock()
    mock_result_prep.scalar_one_or_none.return_value = None

    async def _mock_execute(stmt, *args, **kwargs):
        if "FROM tenders" in str(stmt):
            return mock_result_tender
        return mock_result_prep

    mock_session.execute = AsyncMock(side_effect=_mock_execute)
    mock_session.commit = AsyncMock()
    mock_session.refresh = AsyncMock()
    app.dependency_overrides[get_db_session] = lambda: mock_session
    token = create_session_token("admin@bergag.ma", "admin")
    saved_states = []

    async def _fake_persist(pid, st, sess, updated_by="", tenant_id=None):
        saved_states.append(st)
        return st

    try:
        with (
            patch("src.api.routes.preparation.load_company_profile", return_value=comp),
            patch("src.api.routes.preparation._persist_preparation", side_effect=_fake_persist) as mock_persist,
        ):
            client = TestClient(app)
            resp = client.get(
                f"/api/dossier/{tender.portal_id}/preparer/download/declaration_docx",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200
            assert mock_persist.called
            hist = saved_states[-1]["analysis_meta"]["generation_history"]
            assert hist[-1]["doc_type"] == "declaration_docx"
            assert len(hist[-1]["output_sha256"]) == 64
    finally:
        app.dependency_overrides.clear()


def test_smart_content_aware_column_sizing_across_xlsx_docx_and_pdf():
    """Verify compact ID/unit columns stay tight, amount columns never wrap, and Designation gets remaining width."""
    import io
    from types import SimpleNamespace
    from docx import Document
    from openpyxl import load_workbook
    from src.engine.doc_generator import (
        _docx_bytes_to_pdf,
        generate_devis_docx,
        generate_devis_xlsx,
    )

    tender = SimpleNamespace(
        portal_id=438604,
        reference="75/FNC/ESTSB/26",
        title="Tablette tactile 5G",
        buyer_name="EST Sidi Bennour",
        source_type="bdc",
    )
    prep = {
        "sourcing_items": [
            {
                "item_order": 1,
                "designation": "Tablette tactile 5G, 12 pouces minimum, 6 Go RAM, 128 Go stockage, batterie 10000 mAh, charge rapide 33W",
                "specs": "",
                "unit": "U",
                "quantity": 1,
                "sell_price_ht": 3863.0,
                "tva_rate": 20.0,
            }
        ]
    }
    company = {"raison_social": "Bergag SARL", "ville": "Casablanca", "ice": "001234567000012"}

    # 1. Excel (.XLSX)
    xb = generate_devis_xlsx(tender, prep, company)
    ws = load_workbook(io.BytesIO(xb)).active
    xw = [ws.column_dimensions[chr(64 + i)].width for i in range(1, 10)]
    assert xw[0] <= 6.5  # N° compact
    assert xw[1] >= 45.0  # Désignation wide
    assert xw[7] >= 14.0 and xw[8] >= 14.0  # Total HT / TTC wide enough to avoid ###

    # 2. Word (.DOCX)
    db = generate_devis_docx(tender, prep, company)
    doc = Document(io.BytesIO(db))
    dw = [round(c.width.cm, 2) for c in doc.tables[-1].rows[0].cells]
    assert dw[0] <= 1.2  # N° compact (~0.86 cm)
    assert dw[1] >= 6.5  # Désignation gets remaining width (~6.85 cm)
    assert dw[4] >= 2.0 and dw[6] >= 2.0  # P.U HT & Total HT never wrap

    # 3. PDF (.PDF)
    pb = _docx_bytes_to_pdf(db, "Devis Officiel")
    assert pb.startswith(b"%PDF") and len(pb) > 2000
