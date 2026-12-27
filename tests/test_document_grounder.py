"""Offline-first tests for PDF + vector-grounded required-documents verification."""

from __future__ import annotations

import asyncio
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from src.engine.v3.document_grounder import (
    _strip_binary_garbage,
    apply_grounded_documents_to_register,
    extract_doc_requirements_evidence,
    ground_required_documents_from_pdfs,
)
from src.engine.v3.documentation import build_default_documentation_register


def test_strip_binary_garbage_keeps_french_and_arabic():
    raw = "\n".join([
        "ÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿÿ",
        "INCLUDEPICTURE \"E:\\\\temp\\\\ac.jpg\" \\* MERGEFORMAT",
        "%&'()*456789:CDEFGHIJSTUVWXYZcdefghijstuvwxyz",
        "Le cautionnement provisoire est fixé à 60 000,00 DH.",
        "طلب عروض مفتوح رقم 97/2026 لفائدة إدارة الجمارك",
    ])
    cleaned = _strip_binary_garbage(raw)
    assert "ÿÿÿÿ" not in cleaned
    assert "INCLUDEPICTURE" not in cleaned
    assert "CDEFGHIJ" not in cleaned
    assert "60 000,00 DH" in cleaned
    assert "97/2026" in cleaned


def test_extract_doc_requirements_evidence_flags_missing_rc_vectors():
    rc_text = (
        "ARTICLE 1 : OBJET\nRefonte portails\n"
        + ("blabla intro " * 400)
        + "\nARTICLE 9 : JUSTIFICATION DES CAPACITES\n"
        "a) Déclaration sur l'honneur modèle 9-1\n"
        "b) Cautionnement provisoire 60 000 DH dématérialisé\n"
        "ARTICLE 10 : ENVELOPPES ELECTRONIQUES\nTrois enveloppes distinctes.\n"
        "ARTICLE 15 : PIECES ATTRIBUTAIRE\nAttestation fiscale et CNSS.\n"
        "ARTICLE 18 : RESULTAT DEFINITIF\nFin."
    )
    cps_text = (
        "ARTICLE 14 : ASSURANCES\nAttestation RC obligatoire.\n"
        "ARTICLE 24 : CONFIDENTIALITE\nEngagement signé Annexe 1.\n"
    )
    dce_bundle = {
        "files_included": [
            {"filename": "CPS_Refonte.pdf", "text": cps_text},
            {"filename": "RC_Refonte.pdf", "text": rc_text},
        ]
    }
    # Simulate old buggy index where RC is missing from vectors
    indexed_chunks = [
        {"file_name": "CPS_Refonte.pdf", "text": cps_text},
    ]
    combined, vrev = extract_doc_requirements_evidence(dce_bundle, indexed_chunks=indexed_chunks)
    assert "ARTICLE 9" in combined
    assert "60 000 DH" in combined
    assert "ARTICLE 14" in combined
    assert vrev["rc_chunks_count"] == 0
    assert vrev["cps_chunks_count"] == 1
    assert "RC_Refonte.pdf" in vrev["missing_from_vectors"]
    assert vrev["verified_against_pdfs"] is True


def test_ground_and_merge_replaces_generic_ao_placeholders_and_preserves_overrides():
    base_reg = build_default_documentation_register(
        source_type="ao",
        procurement_compliance={"submission_route": "ELECTRONIC", "sector_regulatory_checks": []},
    )
    assert any(d["document_id"] == "DOC-SUB-ADMIN" for d in base_reg["submission_documents"])

    async def _fake_caller(**kwargs):
        return {
            "parsed": {
                "documents": [
                    {
                        "document_name": "Déclaration sur l'honneur (modèle 9-1)",
                        "document_category": "submission",
                        "requirement_status": "MANDATORY_AT_SUBMISSION",
                        "mandatory_reason": "Exigée par Arrêté 1689-23",
                        "responsible_party": "BIDDER",
                        "source_document": "RC_Refonte.pdf",
                        "legal_article": "RC Art. 9-A-1-b",
                        "elimination_risk": True,
                        "evidence_quote": "la déclaration sur l'honneur, selon le modèle 9-1",
                    },
                    {
                        "document_name": "Cautionnement provisoire dématérialisé (60 000 DH)",
                        "document_category": "submission",
                        "requirement_status": "MANDATORY_AT_SUBMISSION",
                        "mandatory_reason": "Hors portail = éliminatoire",
                        "responsible_party": "BIDDER",
                        "source_document": "RC_Refonte.pdf",
                        "legal_article": "RC Art. 9-A-1-c",
                        "elimination_risk": True,
                        "evidence_quote": "Soixante mille dirhams (60 000,00 DH)",
                    },
                    {
                        "document_name": "Convention de groupement (si groupement)",
                        "document_category": "conditional_eligibility",
                        "requirement_status": "CONDITIONALLY_REQUIRED_AT_SUBMISSION",
                        "mandatory_reason": "En cas de groupement uniquement",
                        "responsible_party": "PARTNER",
                        "source_document": "RC_Refonte.pdf",
                        "legal_article": "RC Art. 9-A-1-f",
                        "elimination_risk": True,
                        "evidence_quote": "convention constitutive du groupement",
                    },
                    {
                        "document_name": "Attestation fiscale (< 1 an)",
                        "document_category": "after_award",
                        "requirement_status": "REQUIRED_AFTER_AWARD",
                        "mandatory_reason": "Situation fiscale régulière",
                        "responsible_party": "BIDDER",
                        "source_document": "RC_Refonte.pdf",
                        "legal_article": "RC Art. 9-A-2-a",
                        "elimination_risk": False,
                        "evidence_quote": "attestation délivrée depuis moins d'un an",
                    },
                    {
                        # Duplicate name test
                        "document_name": "Déclaration sur l'honneur (modèle 9-1)",
                        "document_category": "submission",
                        "requirement_status": "MANDATORY_AT_SUBMISSION",
                        "responsible_party": "BIDDER",
                    },
                ],
                "envelopes_summary": "3 enveloppes électroniques : Admin/Tech, Offre technique, Offre financière.",
                "electronic_signature_rule": "Signature électronique individuelle par pièce (Arrêté 1692-23).",
            },
            "cost_usd": 0.0012,
            "latency_ms": 950,
            "model": "gemini-3.5-flash-lite",
        }

    res = asyncio.run(
        ground_required_documents_from_pdfs(
            source_type="ao",
            title="Refonte portails",
            dce_bundle={"files_included": [{"filename": "RC_Refonte.pdf", "text": "ARTICLE 9 : ..."}]},
            indexed_chunks=[{"file_name": "RC_Refonte.pdf", "text": "ARTICLE 9 : ..."}],
            stage_caller=_fake_caller,
        )
    )
    assert len(res["documents"]) == 4  # duplicate removed
    merged = apply_grounded_documents_to_register(
        base_reg,
        res,
        evidence_overrides={"DOC-PDF-SUB-01": {"evidence_status": "PROVIDED_AND_VALID"}},
    )
    # Generic placeholder replaced by real RC docs!
    sub_ids = [d["document_id"] for d in merged["submission_documents"]]
    assert "DOC-SUB-ADMIN" not in sub_ids
    assert sub_ids == ["DOC-PDF-SUB-01", "DOC-PDF-SUB-02"]
    assert merged["submission_documents"][0]["evidence_status"] == "PROVIDED_AND_VALID"
    assert merged["submission_readiness"] == "READY_WITH_CONDITIONS"
    assert merged["overall_readiness"] == "READY_WITH_CONDITIONS"
    assert merged["pdf_grounded_count"] == 4
    assert merged["vector_review"]["rc_chunks_count"] == 1
    assert any(d["document_id"] == "DOC-AWD-BC" for d in merged["after_award_documents"])
    assert len(merged["delivery_acceptance_payment_documents"]) == 3


def test_read_offer_documents_sync_prioritizes_rc_and_exceeds_60_chunks(tmp_path: Path):
    from src.engine.agent.tools import _read_offer_documents_sync

    zip_path = tmp_path / "tender_999999.zip"
    # Build ZIP where Avis & CPS are large (>60 chunks across multiple pages) and RC is LAST in the ZIP!
    big_cps = "\n\n".join(
        f"--- Page {p} ---\nArticle {p} : clause technique detaillee " + ("x" * 1600)
        for p in range(1, 40)
    )
    rc_txt = "ARTICLE 9 : Dossier administratif, Declaration sur l'honneur modele 9-1, Cautionnement 60 000 DH."
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Avis_fr.txt", "Avis appel d'offres 99/2026")
        zf.writestr("CPS_long.txt", big_cps)
        zf.writestr("RC_final.txt", rc_txt)

    res = _read_offer_documents_sync(999999, "tenant-1", "", 250, attachments_dir=tmp_path)
    assert res["status"] == "ok"
    matches = res["matches"]
    assert len(matches) > 60
    # RC MUST be indexed BEFORE CPS!
    rc_positions = [i for i, m in enumerate(matches) if m["file_name"] == "RC_final.txt"]
    cps_positions = [i for i, m in enumerate(matches) if m["file_name"] == "CPS_long.txt"]
    assert rc_positions and cps_positions
    assert min(rc_positions) < min(cps_positions)
