"""Tests for action-mode driven acquisition guidance and zero false-positive DOCX generation."""

from __future__ import annotations

import io
from types import SimpleNamespace
import uuid
import zipfile

import pytest

from src.engine.compliance.acquisition_service import (
    ACTION_MODE_LABELS,
    generate_acquisition_draft_docx,
    get_procedure_guidance,
)
from src.engine.compliance.taxonomy import load_moroccan_compliance_rules


def _fake_entity(**overrides):
    defaults = dict(
        id=uuid.uuid4(),
        legal_name="NEXENFLOW SOLUTIONS SARL",
        legal_form="sarl",
        bidder_type="standard",
        entity_role="primary",
        ice="001234567000089",
        rc="123456",
        rc_ville="Casablanca",
        cnss="4567890",
        patente="32165498",
        identifiant_fiscal="55443322",
        rib="011780000012345678901234",
        address="12 Bd Zerktouni",
        city="Casablanca",
        representant_name="Hamza El Idrissi",
        representant_qualite="Gérant",
        representant_cin="BE123456",
        capital_mad="100 000",
        banque_nom="Attijariwafa bank",
        banque_agence="Zerktouni",
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _fake_request(doc_type_code: str, workflow_path: str = "B_authority", linked_portal_id=420447):
    return SimpleNamespace(
        id=uuid.uuid4(),
        document_type_code=doc_type_code,
        workflow_path=workflow_path,
        authority_name="Autorité compétente",
        linked_portal_id=linked_portal_id,
    )


def _read_docx_text(raw_bytes: bytes) -> str:
    assert raw_bytes[:2] == b"PK"
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        xml = zf.read("word/document.xml").decode("utf-8", errors="ignore")
    return xml


def test_all_40_rules_have_valid_action_mode_and_steps():
    rules = load_moroccan_compliance_rules()
    assert len(rules) >= 40
    for r in rules:
        proc = r.get("authority_procedure_json") or {}
        mode = proc.get("action_mode")
        assert mode in ACTION_MODE_LABELS, f"{r['document_type_code']} missing valid action_mode"
        assert len(proc.get("steps") or []) >= 2, f"{r['document_type_code']} missing steps"
        assert len(proc.get("supporting_docs") or []) >= 1, f"{r['document_type_code']} missing supporting_docs"


@pytest.mark.parametrize(
    "doc_type_code",
    [
        "esign_certificate_meta",
        "attestation_fiscale",
        "attestation_cnss",
        "bds_cnss",
        "rc_modele_9",
        "auto_entrepreneur_reg",
        "rib",
        "taxe_professionnelle",
        "visite_technique",
        "food_handler_medical",
        "acte_engagement",
        "bpde",
        "devis_bdc",
    ],
)
def test_no_false_positive_docx_on_online_appointment_or_tender_docs(doc_type_code: str):
    guidance = get_procedure_guidance(doc_type_code)
    assert guidance["supports_docx"] is False
    assert guidance["docx_label"] is None

    entity = _fake_entity()
    req = _fake_request(doc_type_code, workflow_path=guidance["workflow_path"])
    with pytest.raises(ValueError, match="Aucun modèle Word"):
        generate_acquisition_draft_docx(entity=entity, req=req)


def test_barid_esign_guidance_is_online_guide_with_cncp_56_note():
    g = get_procedure_guidance("esign_certificate_meta")
    assert g["action_mode"] == "online_guide"
    assert g["supports_docx"] is False
    assert "baridesign.ma" in (g["portal_url"] or "")
    assert "56/2025" in g["legal_note"]
    assert len(g["steps"]) >= 3
    assert len(g["supporting_docs"]) >= 3


@pytest.mark.parametrize(
    "doc_type_code,expected_snippet",
    [
        ("declaration_honneur", "NEXENFLOW"),
        ("procuration_pouvoirs", "PROCURATION"),
        ("convention_groupement", "GROUPEMENT"),
        ("cautionnement_provisoire", "CAUTIONNEMENT PROVISOIRE"),
        ("technical_reference", "RÉFÉRENCE TECHNIQUE"),
        ("oem_authorization", "OEM"),
        ("agent_carte_pro", "LISTE NOMINATIVE"),
        ("btp_qualification", "LETTRE D'ACCOMPAGNEMENT"),
    ],
)
def test_real_docx_templates_generate_valid_documents(doc_type_code: str, expected_snippet: str):
    guidance = get_procedure_guidance(doc_type_code)
    assert guidance["supports_docx"] is True
    if doc_type_code == "btp_qualification":
        assert guidance["docx_is_optional"] is True
    else:
        assert guidance["docx_is_optional"] is False

    entity = _fake_entity()
    member = _fake_entity(legal_name="PARTENAIRE BTP SA", entity_role="consortium_member")
    person = SimpleNamespace(full_name="Karim Benali", cin_or_ref="AB998877", role_title="Agent de sécurité", cnss_number="11223344")
    req = _fake_request(doc_type_code, workflow_path=guidance["workflow_path"])

    fname, content = generate_acquisition_draft_docx(
        entity=entity,
        req=req,
        members=[entity, member],
        personnel=[person],
    )
    assert fname.endswith(".docx")
    xml = _read_docx_text(content)
    assert expected_snippet in xml
    assert "NEXENFLOW" in xml
