"""Offline unit tests for 4-tier sensitivity RBAC, functional profiles, Vault status parity, and unified 1692-23 ZIP pack."""

from __future__ import annotations

import io
from types import SimpleNamespace
import zipfile

from src.api.auth import User as ApiUser
from src.api.routes.documents_hub import (
    _can_access_sensitivity,
    _can_verify_document,
    allowed_sensitivities_for_user,
)
from src.engine.compliance.registry_matcher import enrich_documentation_register_with_tiers
from src.engine.compliance.taxonomy import get_sensitivity_for_doc_type, normalize_sensitivity
from src.engine.v3.envelope_templates import generate_envelope_pack_zip
from src.models.user import User as DBUser


def _make_user(
    role: str = "analyst",
    functional_role: str | None = None,
    custom_permissions: list[str] | None = None,
) -> ApiUser:
    db_u = DBUser(
        email="u@test.ma",
        username="u",
        password_hash="x",
        full_name="Test User",
        role=role,
        functional_role=functional_role,
        custom_permissions=custom_permissions,
    )
    return ApiUser(
        id="00000000-0000-0000-0000-000000000001",
        email=db_u.email,
        full_name=db_u.full_name,
        role=db_u.role,
        title="Test",
        avatar_color="emerald",
        permissions=db_u.permissions,
        functional_role=db_u.functional_role,
        custom_permissions=db_u.custom_permissions,
    )


def test_four_tier_sensitivity_taxonomy():
    assert get_sensitivity_for_doc_type("cv_diploma") == "bid_technical_hr"
    assert get_sensitivity_for_doc_type("passi_auditor") == "bid_technical_hr"
    assert get_sensitivity_for_doc_type("bds_cnss") == "strict_hr_payroll"
    assert get_sensitivity_for_doc_type("bulletins_paie_virements") == "strict_hr_payroll"
    assert get_sensitivity_for_doc_type("financial_statements") == "financial_legal"
    assert get_sensitivity_for_doc_type("technical_reference") == "standard"
    assert normalize_sensitivity("sensitive_hr") == "strict_hr_payroll"


def test_functional_role_presets_and_delegated_verification():
    tech = _make_user(role="analyst", functional_role="tech_lead")
    assert _can_access_sensitivity(tech, "standard")
    assert _can_access_sensitivity(tech, "bid_technical_hr")
    assert not _can_access_sensitivity(tech, "financial_legal")
    assert not _can_access_sensitivity(tech, "strict_hr_payroll")
    assert _can_verify_document(tech, "bid_technical_hr")
    assert not _can_verify_document(tech, "financial_legal")

    cfo = _make_user(role="analyst", functional_role="cfo_finance")
    assert _can_access_sensitivity(cfo, "financial_legal")
    assert not _can_access_sensitivity(cfo, "strict_hr_payroll")
    assert _can_verify_document(cfo, "financial_legal")
    assert not _can_verify_document(cfo, "strict_hr_payroll")

    hr = _make_user(role="analyst", functional_role="hr_compliance")
    assert _can_access_sensitivity(hr, "strict_hr_payroll")
    assert _can_access_sensitivity(hr, "bid_technical_hr")
    assert not _can_access_sensitivity(hr, "financial_legal")
    assert _can_verify_document(hr, "strict_hr_payroll")
    assert _can_verify_document(hr, "bid_technical_hr")

    viewer = _make_user(role="viewer", functional_role="viewer")
    assert allowed_sensitivities_for_user(viewer) == {"standard"}
    assert not _can_verify_document(viewer, "standard")

    # Custom permission override grants HR payroll to an analyst
    custom_analyst = _make_user(
        role="analyst",
        functional_role="bid_manager",
        custom_permissions=["documents:bid_technical_hr", "documents:strict_hr_payroll", "documents:verify_hr"],
    )
    assert _can_access_sensitivity(custom_analyst, "strict_hr_payroll")
    assert not _can_access_sensitivity(custom_analyst, "financial_legal")
    assert _can_verify_document(custom_analyst, "strict_hr_payroll")


def test_registry_matcher_pending_status_and_redaction():
    doc_reg = {
        "submission_documents": [
            {"document_id": "D1", "document_name": "Attestation fiscale"},
            {"document_id": "D2", "document_name": "Pièce 4 : Diplômes certifiés"},
        ]
    }
    vault_docs = [
        {
            "id": "11111111-1111-1111-1111-111111111111",
            "document_type_code": "attestation_fiscale",
            "title": "Attestation Fiscale 2026 Secret.pdf",
            "verification_status": "confirmed",
            "sensitivity_level": "financial_legal",
            "expiry_date": "2099-12-31",
        },
        {
            "id": "22222222-2222-2222-2222-222222222222",
            "document_type_code": "cv_diploma",
            "title": "Diplome Ingénieur.pdf",
            "verification_status": "pending_review",
            "sensitivity_level": "bid_technical_hr",
            "expiry_date": None,
        },
    ]
    # Tech lead sees bid_technical_hr (pending -> AWAITING_VERIFICATION, NOT PRESENT_VALID!)
    # and sees attestation_fiscale as PRESENT_VALID status but access_restricted=True with redacted title/id
    enriched = enrich_documentation_register_with_tiers(
        doc_reg,
        portal_id=437825,
        vault_docs=vault_docs,
        allowed_sensitivities={"standard", "bid_technical_hr"},
    )
    items = enriched["submission_documents"]
    fisc = items[0]
    assert fisc["vault_status"] == "PRESENT_VALID"
    assert fisc["access_restricted"] is True
    assert fisc["matched_vault_doc_id"] is None
    assert fisc["vault_doc_title"] is None

    dipl = items[1]
    assert dipl["vault_status"] == "AWAITING_VERIFICATION"
    assert dipl["access_restricted"] is False
    assert dipl["matched_vault_doc_id"] == "22222222-2222-2222-2222-222222222222"
    assert enriched["tier_summary"]["vault_pending"] == 1


def test_unified_envelope_pack_merges_vault_files_and_manifest():
    tender = SimpleNamespace(
        portal_id=437825,
        reference="AO-12/2026",
        title="Plateforme IA",
        buyer="Ministère Test",
        source_type="ao",
        deadline_at=None,
    )
    prep = {"items": [], "checklist": [], "profiles_needed": []}
    company = {"legal_name": "Bergag SARL", "ice": "001234567000012"}
    fname, zbytes = generate_envelope_pack_zip(
        tender,
        prep,
        company,
        vault_files=[
            {"name": "statuts_societe_statuts.pdf", "content": b"%PDF-1.4 statuts", "folder_slot": "env1"},
            {"name": "cv_diploma_expert.pdf", "content": b"%PDF-1.4 cv", "folder_slot": "env2"},
        ],
        compliance_manifest_md="# Manifeste Test\n- OK",
    )
    assert fname == "Pack_Enveloppes_1692-23_437825.zip"
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        names = set(zf.namelist())
        assert "00_MANIFESTE_CONFORMITE_COFFRE.md" in names
        assert "01_Enveloppe_Admin_Tech/Coffre/statuts_societe_statuts.pdf" in names
        assert "02_Enveloppe_Offre_Technique/Coffre/cv_diploma_expert.pdf" in names


def test_unified_envelope_pack_prioritizes_uploaded_signed_deliverable_over_raw_template():
    tender = SimpleNamespace(
        portal_id=437825,
        reference="AO-12/2026",
        title="Plateforme IA",
        buyer="Ministère Test",
        source_type="ao",
        deadline_at=None,
    )
    prep = {"items": [], "checklist": [], "profiles_needed": []}
    company = {"legal_name": "Bergag SARL", "ice": "001234567000012"}
    _, zbytes = generate_envelope_pack_zip(
        tender,
        prep,
        company,
        uploaded_overrides={
            "acte_engagement": {
                "filename": "Acte_Engagement_Signe.pdf",
                "content": b"%PDF-1.4 signed AE",
                "version": 2,
            }
        },
    )
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        names = set(zf.namelist())
        assert "03_Enveloppe_Offre_Financiere/v2_Acte_Engagement_Signe.pdf" in names
        # Raw auto-generated Acte_Engagement_*.docx must NOT coexist with the user's signed v2 PDF
        assert not any(n.startswith("03_Enveloppe_Offre_Financiere/Acte_Engagement_") for n in names)
        assert zf.read("03_Enveloppe_Offre_Financiere/v2_Acte_Engagement_Signe.pdf") == b"%PDF-1.4 signed AE"
