"""Integration tests for Documents Hub: tenant isolation, AO/BDC matching, conflicts, and acquisition drafts."""

from datetime import date, timedelta
import uuid

import pytest
import pytest_asyncio

from src.engine.agent.submission_audit import compliance_matrix_to_audit_inputs
from src.engine.compliance.acquisition_service import (
    create_acquisition_request,
    generate_acquisition_draft_docx,
    transition_acquisition_request,
)
from src.engine.compliance.bootstrap import ensure_tenant_folders, seed_compliance_rules
from src.engine.compliance.readiness_service import compute_company_readiness
from src.engine.compliance.tender_matcher import match_tender_against_hub
from src.engine.v3.legal_morocco import evaluate_moroccan_legal_compliance
from src.models.documents_hub import (
    CompanyDocument,
    CompanyEntity,
    DocFolder,
)
from src.models.tenant import Tenant
from tests.test_agent_runtime_api import _make_session


@pytest_asyncio.fixture
async def hub_session():
    engine, session = _make_session()
    await seed_compliance_rules(session)
    try:
        yield session
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_ao_vs_bdc_separation_and_tenant_isolation(hub_session):
    t1 = Tenant(id=uuid.uuid4(), slug="alpha-it", company_name="Alpha IT SARL")
    t2 = Tenant(id=uuid.uuid4(), slug="beta-ae", company_name="Beta Auto-Entrepreneur")
    hub_session.add_all([t1, t2])
    await hub_session.flush()

    e1 = CompanyEntity(
        tenant_id=t1.id, entity_role="primary", legal_name="Alpha IT SARL",
        legal_form="sarl", bidder_type="standard", sectors=["it_telecom"], is_primary=True,
    )
    e2 = CompanyEntity(
        tenant_id=t2.id, entity_role="primary", legal_name="Beta AE",
        legal_form="auto_entrepreneur", bidder_type="auto_entrepreneur", sectors=["it_telecom"], is_primary=True,
    )
    hub_session.add_all([e1, e2])
    await hub_session.flush()

    today = date(2026, 12, 25)
    # Tenant 1 has a CONFIRMED fiscal attestation valid for 300+ days, and an UNVERIFIED CNSS attestation
    hub_session.add_all([
        CompanyDocument(
            tenant_id=t1.id, entity_id=e1.id, document_type_code="attestation_fiscale",
            title="Attestation Fiscale 2026", issue_date=today - timedelta(days=30),
            activity_covered="Développement logiciel, audit IT",
            validity_rule_type="max_age_from_event", verification_status="confirmed",
        ),
        CompanyDocument(
            tenant_id=t1.id, entity_id=e1.id, document_type_code="attestation_cnss",
            title="Attestation CNSS Draft", issue_date=today - timedelta(days=10),
            validity_rule_type="max_age_from_event", verification_status="pending_review",
        ),
    ])
    await hub_session.flush()

    # AO check for Tenant 1 (includes conflict text in RC)
    ao_res = await match_tender_against_hub(
        hub_session, tenant_id=t1.id, portal_id=9001, source_type="ao",
        title="Fourniture de serveurs et audit PASSI",
        deadline_at=today + timedelta(days=20),
        dce_text="Le RC exige un Modèle 9 de moins de 3 mois et Barid eSign exclusivement.",
        today=today,
    )
    rows_by_code = {r["rule_code"]: r for r in ao_res["rows"] if r.get("rule_code")}
    assert rows_by_code["AO_ATTESTATION_FISCALE"]["compliance_status"] == "compliant"
    assert rows_by_code["AO_ATTESTATION_CNSS"]["compliance_status"] == "awaiting_verification"
    assert ao_res["summary"]["conflicts"] >= 2
    assert "AO_DECL_HONNEUR" in rows_by_code

    # BDC check for Tenant 1 uses BDC rules (NOT AO 7-day Art. 43 rulebook)
    bdc_res = await match_tender_against_hub(
        hub_session, tenant_id=t1.id, portal_id=9002, source_type="bdc",
        title="Achat matériel informatique",
        deadline_at=today + timedelta(days=4),
        today=today,
    )
    bdc_codes = {r["rule_code"] for r in bdc_res["rows"] if r.get("rule_code")}
    assert "BDC_DEVIS_CHIFFRE" in bdc_codes
    assert "BDC_CONFIRMATION_24H" in bdc_codes
    assert "AO_ACTE_ENGAGEMENT" not in bdc_codes

    # Tenant 2 (auto_entrepreneur) MUST NOT see Tenant 1's fiscal cert AND MUST NOT get standard CNSS rule
    ae_ao = await match_tender_against_hub(
        hub_session, tenant_id=t2.id, portal_id=9001, source_type="ao",
        title="Développement portail web", deadline_at=today + timedelta(days=20), today=today,
    )
    ae_by_code = {r["rule_code"]: r for r in ae_ao["rows"] if r.get("rule_code")}
    assert ae_by_code["AO_ATTESTATION_FISCALE"]["compliance_status"] == "missing_from_hub"
    assert "AO_AUTO_ENTREPRENEUR_REG" in ae_by_code
    assert "AO_ATTESTATION_CNSS" not in ae_by_code

    # Audit bridge helper works cleanly
    ev_items, req_docs = compliance_matrix_to_audit_inputs(ao_res)
    assert len(req_docs) == len(ao_res["rows"])
    assert len(ev_items) >= 2


@pytest.mark.asyncio
async def test_folder_rename_decoupled_from_taxonomy_and_acquisition_workflow(hub_session):
    t = Tenant(id=uuid.uuid4(), slug="gamma-btp", company_name="Gamma BTP SA")
    hub_session.add(t)
    await hub_session.flush()
    e = CompanyEntity(
        tenant_id=t.id, entity_role="primary", legal_name="Gamma BTP SA",
        legal_form="sa", bidder_type="standard", sectors=["btp"], is_primary=True,
    )
    hub_session.add(e)
    await hub_session.flush()

    await ensure_tenant_folders(hub_session, t.id, ["btp"])
    from sqlalchemy import select
    tax_folder = (
        await hub_session.execute(
            select(DocFolder).where(DocFolder.tenant_id == t.id, DocFolder.taxonomy_code == "tax_social")
        )
    ).scalar_one()
    tax_folder.display_name = "Mes Papiers Impôts"
    await hub_session.flush()
    # Re-running folder bootstrap preserves user rename and does not duplicate
    created_again = await ensure_tenant_folders(hub_session, t.id, ["btp"])
    assert created_again == []
    assert tax_folder.display_name == "Mes Papiers Impôts"
    assert tax_folder.taxonomy_code == "tax_social"

    # Readiness dashboard flags missing BTP baseline
    rd = await compute_company_readiness(hub_session, t.id)
    assert rd["counts"]["missing_baseline"] >= 1

    # Acquisition assistant Path B creates a REQUEST LETTER draft (never fabricates certificate)
    req = await create_acquisition_request(
        hub_session, tenant_id=t.id, entity=e,
        document_type_code="attestation_fiscale", actor_email="admin@gamma.ma",
    )
    assert req.workflow_path == "B_authority"
    assert req.lead_time_verified is False
    fname, docx_bytes = generate_acquisition_draft_docx(entity=e, req=req)
    assert fname.startswith("BROUILLON_Demande_")
    assert len(docx_bytes) > 1000

    await transition_acquisition_request(
        hub_session, req=req, new_status="submitted",
        actor_email="admin@gamma.ma", reference_number="DGI-2026-42",
    )
    assert req.status == "submitted"
    assert req.submitted_at is not None


def test_legal_morocco_expanded_sector_triggers():
    res = evaluate_moroccan_legal_compliance(
        source_type="ao",
        title="Travaux BTP, gardiennage et collecte des déchets médicaux",
        line_texts=["Prestation de restauration collective"],
        dce_text="",
    )
    sectors = {c["sector"] for c in res["sector_regulatory_checks"]}
    assert "BTP_CLASSIFICATION" in sectors
    assert "GARDIENNAGE" in sectors
    assert "WASTE_LAW_28_00" in sectors
    assert "FOOD_ONSSA" in sectors


@pytest.mark.asyncio
async def test_wave1_guardrails_activity_coverage_consortium_caution_and_portal_scope(hub_session):
    from src.models.documents_hub import CompanyPersonnel

    t = Tenant(id=uuid.uuid4(), slug="delta-group", company_name="Delta Groupement")
    hub_session.add(t)
    await hub_session.flush()

    lead = CompanyEntity(
        tenant_id=t.id, entity_role="primary", legal_name="Delta Lead SARL",
        legal_form="sarl", bidder_type="consortium", sectors=["food_catering"], is_primary=True,
    )
    partner = CompanyEntity(
        tenant_id=t.id, entity_role="consortium_member", legal_name="Delta Partner SA",
        legal_form="sa", bidder_type="standard", sectors=["food_catering"], is_primary=False,
    )
    hub_session.add_all([lead, partner])
    await hub_session.flush()

    today = date(2026, 12, 25)
    # 1. Activity-scoped fiscal cert with EMPTY activity_covered MUST NOT evaluate compliant
    hub_session.add(CompanyDocument(
        tenant_id=t.id, entity_id=lead.id, document_type_code="attestation_fiscale",
        title="DGI Sans Activité", issue_date=today - timedelta(days=20),
        activity_covered="", validity_rule_type="max_age_from_event", verification_status="confirmed",
    ))
    # 2. Tender-specific caution with amount BELOW required caution
    hub_session.add(CompanyDocument(
        tenant_id=t.id, entity_id=lead.id, document_type_code="cautionnement_provisoire",
        title="Caution 50k", issue_date=today, validity_rule_type="tender_specific",
        verification_status="confirmed", metadata_json={"amount_mad": 50000},
        is_tender_specific=True, source_portal_id=7777,
    ))
    # 3. Multi-subject coverage: 2 food handlers, only 1 with valid 6-month medical exam
    p1 = CompanyPersonnel(tenant_id=t.id, entity_id=lead.id, full_name="Chef Ali", person_category="food_handler")
    p2 = CompanyPersonnel(tenant_id=t.id, entity_id=lead.id, full_name="Aide Nadia", person_category="food_handler")
    hub_session.add_all([p1, p2])
    await hub_session.flush()
    hub_session.add(CompanyDocument(
        tenant_id=t.id, entity_id=lead.id, document_type_code="food_handler_medical",
        title="Visite Ali", scope_type="person", person_id=p1.id,
        issue_date=today - timedelta(days=10), next_review_date=today + timedelta(days=170),
        validity_rule_type="periodic_review", verification_status="confirmed",
    ))
    await hub_session.flush()

    res_7777 = await match_tender_against_hub(
        hub_session, tenant_id=t.id, portal_id=7777, source_type="ao",
        title="Restauration collective hospitalière",
        deadline_at=today + timedelta(days=15),
        caution_required_mad=80000.0,
        award_delivery_offset_days=60,
        today=today,
    )
    assert res_7777["entities_checked"] == 2
    by_key = {r["match_key"]: r for r in res_7777["rows"]}
    # Empty activity_covered => awaiting_verification (no false compliant!)
    assert by_key["rule:AO_ATTESTATION_FISCALE"]["compliance_status"] == "awaiting_verification"
    # Partner entity checked separately => detects Lead's cert cannot cover Partner!
    assert by_key[f"rule:AO_ATTESTATION_FISCALE:{partner.id}"]["compliance_status"] == "wrong_legal_entity"
    # Caution 50k < 80k => wrong_activity_or_scope
    assert by_key["rule:AO_CAUTION_PROVISOIRE"]["compliance_status"] == "wrong_activity_or_scope"
    # Food handler coverage 1/2 => wrong_subject_scope
    assert by_key["rule:SEC_FOOD_MEDICAL_6M"]["compliance_status"] == "wrong_subject_scope"
    assert "1/2" in by_key["rule:SEC_FOOD_MEDICAL_6M"]["required_action"]

    # Tender-specific caution for #7777 MUST NOT leak to #8888
    res_8888 = await match_tender_against_hub(
        hub_session, tenant_id=t.id, portal_id=8888, source_type="ao",
        title="Restauration collective autre marché",
        deadline_at=today + timedelta(days=15),
        today=today,
    )
    by_key_8 = {r["match_key"]: r for r in res_8888["rows"]}
    assert by_key_8["rule:AO_CAUTION_PROVISOIRE"]["compliance_status"] == "missing_from_hub"


@pytest.mark.asyncio
async def test_delete_folder_hard_deletes_empty_custom_and_archives_system_or_non_empty(hub_session):
    from types import SimpleNamespace
    from sqlalchemy import select
    from src.api.routes.documents_hub import delete_folder, list_folders
    from src.models.documents_hub import DocFolderLink

    t = Tenant(id=uuid.uuid4(), slug="del-folder-test", company_name="Del Folder SARL")
    hub_session.add(t)
    await hub_session.flush()
    e = CompanyEntity(
        tenant_id=t.id, entity_role="primary", legal_name="Del Folder SARL",
        legal_form="sarl", bidder_type="standard", sectors=["it_telecom"], is_primary=True,
    )
    hub_session.add(e)
    await hub_session.flush()
    user = SimpleNamespace(id=t.id, email="admin@delfolder.ma", role="admin", tenant_id=t.id)
    if not hasattr(hub_session, "delete"):
        async def _async_delete(obj):
            hub_session._s.delete(obj)
        hub_session.delete = _async_delete
    if not hasattr(hub_session, "refresh"):
        async def _async_refresh(obj):
            hub_session._s.refresh(obj)
        hub_session.refresh = _async_refresh

    await ensure_tenant_folders(hub_session, t.id, ["it_telecom"])
    await hub_session.commit()

    # 1. Empty custom folder with a child folder -> hard-deleted, child reparented to None
    custom = DocFolder(tenant_id=t.id, display_name="Temp Custom", is_system=False, sort_order=99)
    hub_session.add(custom)
    await hub_session.flush()
    child = DocFolder(tenant_id=t.id, parent_id=custom.id, display_name="Nested Child", is_system=False, sort_order=100)
    hub_session.add(child)
    await hub_session.commit()

    res_custom = await delete_folder(str(custom.id), session=hub_session, current_user=user)
    assert res_custom["mode"] == "deleted"
    assert (await hub_session.execute(select(DocFolder).where(DocFolder.id == custom.id))).scalar_one_or_none() is None
    await hub_session.refresh(child)
    assert child.parent_id is None

    # 2. System folder -> soft-archived and NOT recreated by ensure_tenant_folders()
    tax_folder = (
        await hub_session.execute(
            select(DocFolder).where(DocFolder.tenant_id == t.id, DocFolder.taxonomy_code == "tax_social")
        )
    ).scalar_one()
    res_sys = await delete_folder(str(tax_folder.id), session=hub_session, current_user=user)
    assert res_sys["mode"] == "archived"
    await hub_session.refresh(tax_folder)
    assert tax_folder.archived_at is not None

    recreated = await ensure_tenant_folders(hub_session, t.id, ["it_telecom"])
    assert recreated == []
    listed = await list_folders(include_archived=False, session=hub_session, current_user=user)
    assert all(f["id"] != str(tax_folder.id) for f in listed["folders"])

    # 3. Non-empty custom folder -> soft-archived (documents stay linked/accessible)
    doc = CompanyDocument(
        tenant_id=t.id, entity_id=e.id, document_type_code="other_document", title="Keep Safe",
        validity_rule_type="manual_review", verification_status="confirmed",
    )
    hub_session.add(doc)
    await hub_session.flush()
    hub_session.add(DocFolderLink(tenant_id=t.id, folder_id=child.id, document_id=doc.id))
    await hub_session.commit()

    res_non_empty = await delete_folder(str(child.id), session=hub_session, current_user=user)
    assert res_non_empty["mode"] == "archived"
    await hub_session.refresh(child)
    assert child.archived_at is not None
    assert (await hub_session.execute(select(CompanyDocument).where(CompanyDocument.id == doc.id))).scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_readiness_critical_queue_segmented_by_phase_and_clean_french(hub_session):
    t = Tenant(id=uuid.uuid4(), slug="phase-seg-test", company_name="MedPhase SARL")
    hub_session.add(t)
    await hub_session.flush()
    e = CompanyEntity(
        tenant_id=t.id, entity_role="primary", legal_name="MedPhase SARL",
        legal_form="sarl", bidder_type="standard", sectors=["healthcare_medical"], is_primary=True,
    )
    hub_session.add(e)
    await hub_session.flush()

    today = date(2026, 12, 25)
    # Add one expired document in the vault -> must appear FIRST in expired_docs phase
    hub_session.add(CompanyDocument(
        tenant_id=t.id, entity_id=e.id, document_type_code="rib",
        title="Ancien RIB Expiré", expiry_date=today - timedelta(days=5),
        validity_rule_type="fixed_expiry", verification_status="confirmed",
    ))
    await hub_session.flush()

    rd = await compute_company_readiness(hub_session, t.id, today=today)
    crit = rd["queues"]["critical"]
    assert len(crit) >= 5
    # 1. No raw English "stage :" leaks into any user-facing reason
    for item in crit:
        for reason in item.get("reasons") or []:
            assert "stage :" not in reason.lower()
        assert item.get("phase_key") in ("expired_docs", "bid_submission", "provisional_award", "pre_mobilisation", "execution")
        assert item.get("procedure_type") in ("ao", "bdc", "both")

    # 2. Ordering: expired_docs first, then bid_submission (general before sector-specific), then provisional_award
    phase_rank = {"expired_docs": 0, "bid_submission": 1, "provisional_award": 2, "pre_mobilisation": 3, "execution": 4}
    ranks = [phase_rank[x["phase_key"]] for x in crit]
    assert ranks == sorted(ranks)
    assert crit[0]["phase_key"] == "expired_docs"

    # Within bid_submission, general baseline items come before healthcare_medical sector-specific items
    bid_items = [x for x in crit if x["phase_key"] == "bid_submission"]
    sector_flags = [1 if x.get("is_sector_specific") else 0 for x in bid_items]
    assert sector_flags == sorted(sector_flags)

    # 3. critical_by_phase summary matches actual list counts
    cbp = rd["critical_by_phase"]
    assert sum(cbp.values()) == len(crit)
    assert cbp["expired_docs"] == 1
    assert cbp["bid_submission"] >= 1
    assert cbp["provisional_award"] >= 1


@pytest.mark.asyncio
async def test_acquisition_request_idempotent_and_deletable(hub_session):
    from types import SimpleNamespace
    from sqlalchemy import select
    from src.api.routes.documents_hub import delete_request_endpoint
    from src.models.documents_hub import DocAcquisitionRequest

    t = Tenant(id=uuid.uuid4(), slug="req-dedup-test", company_name="ReqDedup SARL")
    hub_session.add(t)
    await hub_session.flush()
    e = CompanyEntity(
        tenant_id=t.id, entity_role="primary", legal_name="ReqDedup SARL",
        legal_form="sarl", bidder_type="standard", sectors=["it_telecom"], is_primary=True,
    )
    hub_session.add(e)
    await hub_session.flush()
    user = SimpleNamespace(id=t.id, email="admin@reqdedup.ma", role="admin", tenant_id=t.id)
    if not hasattr(hub_session, "delete"):
        async def _async_delete(obj):
            hub_session._s.delete(obj)
        hub_session.delete = _async_delete

    # Double-clicking "Préparer" reuses the exact same open request instead of duplicating
    r1 = await create_acquisition_request(
        hub_session, tenant_id=t.id, entity=e,
        document_type_code="rib", actor_email="admin@reqdedup.ma",
    )
    r2 = await create_acquisition_request(
        hub_session, tenant_id=t.id, entity=e,
        document_type_code="rib", actor_email="admin@reqdedup.ma",
    )
    assert r1.id == r2.id
    assert getattr(r2, "_reused", False) is True

    # Delete removes the row permanently
    res = await delete_request_endpoint(str(r1.id), session=hub_session, current_user=user)
    assert res["deleted"] is True
    assert (await hub_session.execute(select(DocAcquisitionRequest).where(DocAcquisitionRequest.id == r1.id))).scalar_one_or_none() is None

    # After deletion, creating again creates a fresh request cleanly
    r3 = await create_acquisition_request(
        hub_session, tenant_id=t.id, entity=e,
        document_type_code="rib", actor_email="admin@reqdedup.ma",
    )
    assert r3.id != r1.id
    assert getattr(r3, "_reused", False) is False
