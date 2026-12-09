"""Offline tests verifying executive A4 PDF generation for BDC and AO across exec/rfq/full modes."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from pypdf import PdfReader

from src.api.auth import User, get_file_download_user
from src.api.main import app
from src.api.routes.feed import TenderDetailResponse
from src.database.session import get_db_session
from src.engine.pdf_dossier import build_tender_pdf_bytes


def _extract_pdf_text(pdf_bytes: bytes) -> tuple[int, str]:
    assert pdf_bytes.startswith(b"%PDF-")
    reader = PdfReader(BytesIO(pdf_bytes))
    text = "\n".join((page.extract_text() or "") for page in reader.pages)
    return len(reader.pages), text


def _sample_bdc_payload(item_count: int = 12) -> dict:
    dl = (datetime.now(timezone.utc) + timedelta(hours=36)).strftime("%d/%m/%Y %H:%M")
    pub = datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M")
    return {
        "portal_id": 425550,
        "source_type": "bdc",
        "reference": "84-BC-ENSA-2026",
        "title": "Fourniture et installation d'une plateforme d'analyse IA et automatisation",
        "buyer_name": "ENSA TANGER",
        "execution_location": "Tanger",
        "main_category": "Fournitures",
        "published_at": pub,
        "deadline_at": dl,
        "status": "active",
        "match_score": 64.0,
        "decision_verdict": "CONSIDER",
        "coverage_score": 100.0,
        "llm_reasoning": (
            "⚡ Moteur Hybride Unifié (Score: 64%, IA: 55%, Bordereau: 100%) — "
            "Domaine : Intelligence Artificielle & Automatisation. "
            "Technologies : Intelligence Artificielle, Python. "
            "⚠️ Arbitrage Requis : Consultation mixte avec partenaire matériel. "
            "• 🧠 Modèle calibré par retours d'expérience (+2.5% sur: technique) "
            "• 🎯 Préférence Swipe (Fournitures: -1%)"
        ),
        "red_flags": ["Délai de soumission très court (< 24h)", "Matériel spécifique exigé"],
        "dedicated_risk": {
            "score": 45,
            "label": "Vigilance Modérée",
            "reasons": ["Acheteur captif : TECH PARTNER SARL gagne 55% (6/11)"],
            "dominant_winner": {"name": "TECH PARTNER SARL", "wins": 6, "total": 11, "share_pct": 55.0},
        },
        "ai_matching": {
            "matching_rate": 55.0,
            "rating_label": "Pertinent (Mixte)",
            "verdict": "CONSIDER",
            "confidence": 0.8,
            "primary_domain": "Intelligence Artificielle & Automatisation",
            "detected_technologies": ["Intelligence Artificielle", "Python"],
            "strategic_recommendation": "Consultation mixte : mobiliser un partenaire matériel avant remise.",
            "diagnostic_summary": "Prestation mixte logiciel IA + infrastructure matériel.",
        },
        "portal_url": "https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDetailConsultation&refConsultation=425550",
        "line_items": [
            {
                "item_order": i,
                "designation": f"Poste {i} - Serveur GPU & Module Logiciel IA",
                "technical_specs": "RAM: 64 Go ECC; GPU: RTX 24Go; Garantie: 36 mois sur site; Livraison: Tanger",
                "unit": "U",
                "quantity": 2.0,
                "tva_rate": 20.0,
            }
            for i in range(1, item_count + 1)
        ],
    }


def _sample_ao_payload() -> dict:
    dl = (datetime.now(timezone.utc) + timedelta(days=12)).strftime("%d/%m/%Y %H:%M")
    pub = datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M")
    return {
        "portal_id": 10001065517,
        "source_type": "ao",
        "reference": "AO-42/2026",
        "title": "Conception, développement et déploiement d'un portail décisionnel Cloud",
        "buyer_name": "Agence Nationale de Développement Digital",
        "execution_location": "Rabat",
        "main_category": "Services",
        "published_at": pub,
        "deadline_at": dl,
        "status": "active",
        "match_score": 88.0,
        "decision_verdict": "GO",
        "coverage_score": 92.0,
        "llm_reasoning": "⚡ Moteur Hybride Unifié (Score: 88%, IA: 90%, Bordereau: 92%) — Domaine : Data & Cloud. Technologies : FastAPI, PostgreSQL.",
        "red_flags": ["Attestation CNSS et régularité fiscale exigées"],
        "ao_detail": {
            "procedure_type": "AOO",
            "attribution_mode": "Mieux-disant",
            "estimation_mad": 1450000.0,
            "caution_provisoire_mad": 25000.0,
            "visite_obligatoire": True,
            "visite_date": "18/12/2026 à 10:00",
            "lieu_ouverture_plis": "Salle de réunion, Siège ADD Rabat",
            "modalites_reponse": "Dépôt électronique (Dossier Admin, Technique & Offre Financière)",
            "contact_administratif": {"name": "M. Alami", "email": "marches@add.gov.ma"},
            "references_requises": ["2 attestations Data/Cloud > 500k DH", "ISO 27001 souhaitée"],
            "lots": [
                {"lot_num": 1, "title": "Lot 1 - Plateforme BI & Data Lake", "estimation_mad": 950000.0, "caution_mad": 15000.0},
                {"lot_num": 2, "title": "Lot 2 - Accompagnement & TMA", "estimation_mad": 500000.0, "caution_mad": 10000.0},
            ],
        },
        "line_items": [],
    }


def test_bdc_pdf_exec_rfq_full_layouts_and_redaction():
    bdc = _sample_bdc_payload(item_count=12)
    pricing = {
        "base_cost_ht": 140000.0,
        "floor_price_ttc": 168000.0,
        "recommended_bid_ttc": 210000.0,
        "gross_margin_mad": 42000.0,
        "target_margin_pct": 25.0,
    }
    sim = {
        "price_estimation": {"median_mad": 225199.0, "p25_mad": 180000.0, "p75_mad": 260000.0, "sample_size": 7},
        "top_competitors": [{"winner_name": "TECH PARTNER SARL", "wins_count": 6, "same_buyer_wins": 4, "avg_amount_mad": 215000.0}],
        "similar_awards": [{"similarity_pct": 84, "title": "Solution IA Campus", "winner_name": "ALPHA DATA", "amount_ttc": 225199.0}],
    }
    company = {"company_name": "BERGAG SOLUTIONS SARL", "city": "Casablanca", "ice": "001234567000089", "email": "contact@bergag.ma"}

    # 1. EXEC mode: compact 1-2 pages with truncated item summary & price corridor
    exec_bytes = build_tender_pdf_bytes(tender=bdc, mode="exec", pricing=pricing, similar_awards=sim, company_profile=company)
    exec_pages, exec_text = _extract_pdf_text(exec_bytes)
    assert exec_pages <= 2
    assert "CONSIDER" in exec_text
    assert "84-BC-ENSA-2026" in exec_text
    assert "Page 1 /" in exec_text
    assert "6 autre(s) article(s)" in exec_text

    # 2. RFQ mode: strict external-safe redaction (zero internal scores, Art. 91, competitors, margins)
    rfq_bytes = build_tender_pdf_bytes(tender=bdc, mode="rfq", pricing=pricing, similar_awards=sim, company_profile=company)
    rfq_pages, rfq_text = _extract_pdf_text(rfq_bytes)
    assert rfq_pages >= 1
    assert "BERGAG SOLUTIONS SARL" in rfq_text
    assert "DEMANDE DE PRIX" in rfq_text
    assert "P.U. HT" in rfq_text
    assert "Poste 12 - Serveur GPU" in rfq_text
    for forbidden in ("CONSIDER", "VERDICT BERGAG", "TECH PARTNER SARL", "ALPHA DATA", "210 000 DH", "42 000 DH", "Art. 91"):
        assert forbidden not in rfq_text

    # 3. FULL mode: complete items + buyer integrity + attachments inventory
    full_bytes = build_tender_pdf_bytes(
        tender=bdc,
        mode="full",
        pricing=pricing,
        similar_awards=sim,
        attachment_files=[{"filename": "CPS_84_ENSA.pdf", "is_cps": True, "size_formatted": "420 Ko"}],
        company_profile=company,
    )
    full_pages, full_text = _extract_pdf_text(full_bytes)
    assert full_pages >= 2
    assert "Poste 12 - Serveur GPU" in full_text
    assert "TECH PARTNER SARL" in full_text
    assert "CPS_84_ENSA.pdf" in full_text
    assert "Page 2 /" in full_text


def test_ao_pdf_full_and_rfq_include_ao_clauses_and_lots():
    ao = _sample_ao_payload()
    pricing = {"recommended_bid_ttc": 1380000.0, "target_margin_pct": 20.0}
    company = {"company_name": "BERGAG SOLUTIONS SARL"}

    full_bytes = build_tender_pdf_bytes(tender=ao, mode="full", pricing=pricing, company_profile=company)
    pages, txt = _extract_pdf_text(full_bytes)
    assert pages >= 1
    assert "Lot 1 - Plateforme BI & Data Lake" in txt
    assert "Lot 2 - Accompagnement & TMA" in txt
    assert "Salle de réunion, Siège ADD Rabat" in txt
    assert "ISO 27001" in txt
    assert "marches@add.gov.ma" in txt
    assert "VISITE DES LIEUX OBLIGATOIRE" in txt

    rfq_bytes = build_tender_pdf_bytes(tender=ao, mode="rfq", pricing=pricing, company_profile=company)
    _, rfq_txt = _extract_pdf_text(rfq_bytes)
    assert "Lot 1 - Plateforme BI & Data Lake" in rfq_txt
    assert "Offre HT (DH)" in rfq_txt
    assert "VERDICT BERGAG" not in rfq_txt
    assert "1 380 000 DH" not in rfq_txt


def test_export_pdf_endpoint_returns_valid_pdf_binary():
    admin_user = User(
        id="u1",
        email="admin@bergag.ma",
        full_name="Admin Test",
        title="Admin",
        role="admin",
        avatar_color="emerald",
        permissions=["*"],
        allowed_profiles=["*"],
    )
    mock_sess = AsyncMock()

    async def _override_db():
        yield mock_sess

    detail_model = TenderDetailResponse(**_sample_bdc_payload(item_count=4))
    app.dependency_overrides[get_file_download_user] = lambda: admin_user
    app.dependency_overrides[get_db_session] = _override_db

    try:
        client = TestClient(app)
        with patch("src.api.routes.feed.get_tender_detail", AsyncMock(return_value=detail_model)):
            resp = client.get("/api/tenders/425550/export-pdf?mode=rfq")
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("application/pdf")
            assert "Bergag_BDC_425550_RFQ_Fournisseur" in resp.headers.get("content-disposition", "")
            pages, txt = _extract_pdf_text(resp.content)
            assert pages >= 1
            assert "DEMANDE DE PRIX" in txt
            assert "CONSIDER" not in txt
    finally:
        app.dependency_overrides.clear()
