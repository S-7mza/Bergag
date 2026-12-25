"""Unit tests for Documents Hub validity engine, storage security, and anti-hallucination extraction."""

from datetime import date, timedelta
import pytest

from src.engine.compliance.doc_extractor import extract_metadata_heuristic
from src.engine.compliance.taxonomy import (
    build_proposed_folder_plan,
    load_moroccan_compliance_rules,
    normalize_sector_codes,
)
from src.engine.compliance.validity_engine import (
    compute_entity_change_flags,
    evaluate_document_validity,
)
from src.services.vault_storage import VaultSecurityError, VaultStorageService


def test_max_age_strict_365_boundary_at_award_delivery():
    today = date(2026, 12, 25)
    # 364 days old at delivery => compliant (if confirmed)
    issue_ok = today - timedelta(days=334)
    delivery = today + timedelta(days=30)  # age at delivery = 364 < 365
    ev_ok = evaluate_document_validity(
        verification_status="confirmed",
        validity_rule_type="max_age_from_event",
        issue_date=issue_ok,
        max_age_days=365,
        target_date=delivery,
        today=today,
    )
    assert ev_ok.status == "compliant"
    assert ev_ok.age_at_event_days == 364

    # 365 days old at delivery (even though valid today at 335 days!) => expiring_before_required_stage
    issue_edge = today - timedelta(days=335)
    ev_edge = evaluate_document_validity(
        verification_status="confirmed",
        validity_rule_type="max_age_from_event",
        issue_date=issue_edge,
        max_age_days=365,
        target_date=delivery,
        today=today,
    )
    assert ev_edge.status == "expiring_before_required_stage"
    assert ev_edge.age_at_event_days == 365

    # Already 365 days old today => max_age_exceeded
    ev_old = evaluate_document_validity(
        verification_status="confirmed",
        validity_rule_type="max_age_from_event",
        issue_date=today - timedelta(days=365),
        max_age_days=365,
        target_date=today,
        today=today,
    )
    assert ev_old.status == "max_age_exceeded"


def test_lead_time_forecasting_escalates_before_expiry():
    today = date(2026, 12, 25)
    # Expires in 30 days, but lead time is 45 days => immediate urgent action!
    ev = evaluate_document_validity(
        verification_status="confirmed",
        validity_rule_type="fixed_expiry",
        expiry_date=today + timedelta(days=30),
        estimated_lead_time_days=45,
        target_date=today + timedelta(days=10),
        today=today,
    )
    assert ev.status == "compliant"
    assert ev.lead_time_breached is True
    assert ev.urgency_bucket == "urgent"


def test_unverified_upload_never_evaluates_compliant():
    today = date(2026, 12, 25)
    ev = evaluate_document_validity(
        verification_status="pending_review",
        validity_rule_type="fixed_expiry",
        expiry_date=today + timedelta(days=200),
        today=today,
    )
    assert ev.status == "awaiting_verification"


def test_periodic_review_btp_and_food_medical():
    today = date(2026, 12, 25)
    # 5-year BTP cert still far from expiry, but biennial review overdue!
    ev = evaluate_document_validity(
        verification_status="confirmed",
        validity_rule_type="periodic_review",
        expiry_date=today + timedelta(days=700),
        next_review_date=today - timedelta(days=5),
        today=today,
    )
    assert ev.status == "expired"
    assert ev.urgency_bucket == "critical"


def test_event_driven_entity_change_flags():
    assert "7 jours" in (compute_entity_change_flags("gardiennage_autorisation", "event_driven", ["representant_name"]) or "")
    assert "1 mois" in (compute_entity_change_flags("medical_establishment_decl", "event_driven", ["address"]) or "")
    assert compute_entity_change_flags("rib", "event_driven", ["rib"]) is not None
    assert compute_entity_change_flags("technical_reference", "no_fixed_expiry_status_check", ["rib"]) is None


def test_vault_storage_blocks_private_keys_and_traversal(tmp_path):
    svc = VaultStorageService(base_dir=tmp_path)
    import uuid
    tid = uuid.uuid4()

    with pytest.raises(VaultSecurityError):
        svc.store(tid, "my_esign.p12", b"fake-p12-bytes")
    with pytest.raises(VaultSecurityError):
        svc.store(tid, "priv.key", b"fake-key-bytes")
    with pytest.raises(VaultSecurityError):
        svc.store(tid, "innocent.txt", b"-----BEGIN RSA PRIVATE KEY-----\nabc")
    with pytest.raises(VaultSecurityError):
        svc.resolve_path(tid, "../../etc/passwd")

    stored = svc.store(tid, "attestation_cnss.pdf", b"%PDF-1.4\nhello world")
    assert svc.read_bytes(tid, stored["storage_rel_path"]).startswith(b"%PDF")


def test_extractor_never_invents_missing_expiry_date():
    text = "Direction Générale des Impôts — Attestation de régularité fiscale délivrée le 10/11/2026. N° DGI-9988."
    meta = extract_metadata_heuristic(text, "fiscale.pdf")
    assert meta["document_type_code"] == "attestation_fiscale"
    assert meta["issue_date"] == "2026-11-10"
    assert meta["expiry_date"] is None
    assert meta["needs_confirmation"] is True


def test_dynamic_folder_plan_and_rulebook_integrity():
    it_plan = build_proposed_folder_plan(normalize_sector_codes(["IT & Cybersécurité"]))
    btp_plan = build_proposed_folder_plan(normalize_sector_codes(["BTP"]))
    it_codes = {f["taxonomy_code"] for f in it_plan}
    btp_codes = {f["taxonomy_code"] for f in btp_plan}
    assert "it_passi_dgssi" in it_codes and "btp_qualification" not in it_codes
    assert "btp_qualification" in btp_codes and "it_passi_dgssi" not in btp_codes

    rules = load_moroccan_compliance_rules()
    codes = {r["rule_code"] for r in rules}
    assert "AO_DECL_HONNEUR" in codes
    assert "AO_ATTESTATION_FISCALE" in codes
    assert "AO_ATTESTATION_CNSS" in codes
    assert "BDC_DEVIS_CHIFFRE" in codes
    assert "BDC_CONFIRMATION_24H" in codes
    # Verify CNSS rule excludes auto_entrepreneur (Art. 28)
    cnss = next(r for r in rules if r["rule_code"] == "AO_ATTESTATION_CNSS")
    assert "auto_entrepreneur" not in cnss["bidder_types"]
    # Verify Modèle 9 has no invented max_age_days
    m9 = next(r for r in rules if r["rule_code"] == "AO_RC_MODELE_9")
    assert m9.get("max_age_days") is None


def test_bidder_type_change_flags_art28_documents():
    assert "Art. 28" in (compute_entity_change_flags("attestation_cnss", "max_age_from_event", ["bidder_type"]) or "")
    assert "Art. 28" in (compute_entity_change_flags("auto_entrepreneur_reg", "max_age_from_event", ["bidder_type"]) or "")
    assert "Art. 28" in (compute_entity_change_flags("declaration_honneur", "tender_specific", ["bidder_type"]) or "")
    assert compute_entity_change_flags("visite_technique", "fixed_expiry", ["bidder_type"]) is None


def test_specialist_rules_not_triggered_on_unrelated_bdc():
    from types import SimpleNamespace
    from src.engine.compliance.tender_matcher import _is_rule_triggered_by_corpus, detect_tender_sectors

    seo_title = "Publicité et référencement de l’Application Mobile ARTISWAY dédiée aux points d’intérêt en lien avec l’artisanat."
    assert detect_tender_sectors(seo_title, fallback_sectors=None) == []

    for code in ("anrt_equipment_approval", "passi_provider", "passi_auditor", "oem_authorization"):
        rule = SimpleNamespace(document_type_code=code, mandatory_by_default=False)
        assert _is_rule_triggered_by_corpus(rule, seo_title) is False

    # When explicitly mentioned in notice/DCE, specialist rules DO trigger
    assert _is_rule_triggered_by_corpus(
        SimpleNamespace(document_type_code="passi_provider", mandatory_by_default=False),
        "Prestation d'audit de sécurité et pentest (PASSI DGSSI)",
    ) is True
    assert _is_rule_triggered_by_corpus(
        SimpleNamespace(document_type_code="anrt_equipment_approval", mandatory_by_default=False),
        "Fourniture de routeurs WiFi et terminaux télécom agréés ANRT",
    ) is True
    assert _is_rule_triggered_by_corpus(
        SimpleNamespace(document_type_code="oem_authorization", mandatory_by_default=False),
        "Fourniture de serveurs avec lettre d'autorisation constructeur (OEM)",
    ) is True
