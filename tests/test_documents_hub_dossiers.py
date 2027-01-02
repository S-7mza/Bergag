"""Offline unit & integration tests for Documents Hub AO/BDC Dossiers (Phases 1–2)."""

from __future__ import annotations

import ast
from datetime import date, timedelta
import io
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch
import uuid
import zipfile

from fastapi import HTTPException, UploadFile
import pytest
import pytest_asyncio

from src.api.auth import User as ApiUser
from src.api.routes import documents_hub as hub_routes
from src.api.routes.pages import _VALID_DOCUMENTS_TABS
from src.engine.compliance.bootstrap import ensure_tenant_folders, seed_compliance_rules
from src.engine.compliance.prep_folder_service import resolve_envelope_key
from src.engine.compliance.readiness_service import compute_company_readiness
from src.engine.compliance.taxonomy import DOC_TYPE_META
from src.models.documents_hub import CompanyDocument, CompanyEntity, DocFolder, DocFolderLink
from src.models.tenant import Tenant
from src.models.user import User as DBUser
from src.services.vault_storage import VaultStorageService
from tests.test_agent_runtime_api import _make_session


def _api_user(tenant_id: uuid.UUID, role: str = "admin", functional_role: str | None = None, email: str = "u@test.ma") -> ApiUser:
    db_u = DBUser(
        email=email,
        username=email.split("@")[0],
        password_hash="x",
        full_name="Test User",
        role=role,
        functional_role=functional_role,
    )
    return ApiUser(
        id=str(uuid.uuid4()),
        email=db_u.email,
        full_name=db_u.full_name,
        role=db_u.role,
        title="Test",
        avatar_color="emerald",
        permissions=db_u.permissions,
        tenant_id=str(tenant_id),
        functional_role=db_u.functional_role,
        custom_permissions=db_u.custom_permissions,
    )


@pytest_asyncio.fixture
async def hub_env():
    engine, session = _make_session()
    await seed_compliance_rules(session)
    tenant = Tenant(id=uuid.uuid4(), slug=f"t-{uuid.uuid4().hex[:6]}", company_name="Test Co SARL")
    session.add(tenant)
    await session.flush()
    entity = CompanyEntity(
        tenant_id=tenant.id,
        entity_role="primary",
        legal_name="Test Co SARL",
        legal_form="sarl",
        bidder_type="standard",
        sectors=["it_telecom"],
        is_primary=True,
    )
    session.add(entity)
    await session.flush()
    await ensure_tenant_folders(session, tenant.id, ["it_telecom"])
    await session.commit()
    try:
        yield session, tenant, entity
    finally:
        engine.dispose()


def test_migration_062_metadata_invariants():
    path = Path("alembic/versions/062_doc_folder_dossier_meta.py")
    assert path.exists()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    values = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            if isinstance(node.value, ast.Constant):
                values[node.target.id] = node.value.value
    assert values["revision"] == "062_doc_folder_dossier_meta"
    assert len(values["revision"]) <= 32
    assert values["down_revision"] == "061_rls_workspace_and_actions"


def test_historical_doc_types_and_envelope_routing():
    expected_codes = [
        "memoire_technique_depose",
        "offre_financiere_signee",
        "bon_commande_signe",
        "marche_signe",
        "ordre_service",
        "cautionnement_definitif",
        "mainlevee_caution",
        "pv_reception_provisoire",
        "pv_reception_definitive",
        "decompte_facture",
    ]
    for code in expected_codes:
        assert code in DOC_TYPE_META, f"Missing {code} in DOC_TYPE_META"

    # 3-envelope mode
    assert resolve_envelope_key("offre_financiere_signee", "3_env") == "env3"
    assert resolve_envelope_key("decompte_facture", "3_env") == "env3"
    assert resolve_envelope_key("memoire_technique_depose", "3_env") == "env2"
    assert resolve_envelope_key("pv_reception_provisoire", "3_env") == "env2"
    assert resolve_envelope_key("pv_reception_definitive", "3_env") == "env2"
    assert resolve_envelope_key("bon_commande_signe", "3_env") == "env1"
    assert resolve_envelope_key("marche_signe", "3_env") == "env1"
    assert resolve_envelope_key("cautionnement_definitif", "3_env") == "env1"

    # 2-envelope mode
    assert resolve_envelope_key("offre_financiere_signee", "2_env") == "env2"
    assert resolve_envelope_key("decompte_facture", "2_env") == "env2"
    assert resolve_envelope_key("memoire_technique_depose", "2_env") == "env1"
    assert resolve_envelope_key("pv_reception_provisoire", "2_env") == "env1"


def test_dossiers_tab_wired_in_pages_and_template():
    assert "dossiers" in _VALID_DOCUMENTS_TABS
    html = Path("src/api/templates/pages/documents_hub.html").read_text(encoding="utf-8")
    js = Path("src/api/static/js/documents_hub.js").read_text(encoding="utf-8")
    assert "activeTab === 'dossiers'" in html
    assert "documents_hub.js?v=" in html
    assert "downloadDossierZip" in html
    assert "activeDossierWorkspace" in html
    assert "triageQueue" in html
    assert "setUploadDestination('permanent')" in html
    assert "setUploadDestination('dossier')" in html
    assert "Promouvoir en référence réutilisable" in html
    assert "openDossierWorkspace" in js
    assert "confirmTriageUpload" in js
    assert "promoteDocToReusable" in js
    assert "docDisplayStatusLabel" in js


@pytest.mark.asyncio
async def test_live_hub_sync_usage_counts_and_dossier_checklist(hub_env, tmp_path):
    session, tenant, entity = hub_env
    admin = _api_user(tenant.id, role="admin", email="admin@test.ma")
    storage = VaultStorageService(base_dir=tmp_path)

    # Create 2 active live tender_prep dossiers (1 AO with 3 envs + 1 flat BDC) + 1 historical archive
    ao_root = DocFolder(
        tenant_id=tenant.id,
        taxonomy_code="tender_prep:9001",
        display_name="AO 90/2026 — Audit SI",
        sort_order=100,
    )
    bdc_root = DocFolder(
        tenant_id=tenant.id,
        taxonomy_code="tender_prep:9002",
        display_name="BDC 12/2026 — Licences",
        sort_order=110,
    )
    hist_root = DocFolder(
        tenant_id=tenant.id,
        taxonomy_code="historical_dossier:abcd1234",
        display_name="AO 10/2024 — Archive",
        dossier_meta={"kind": "ao", "is_historical": True, "outcome": "won", "year": 2024},
        sort_order=200,
    )
    session.add_all([ao_root, bdc_root, hist_root])
    await session.flush()
    ao_env1 = DocFolder(
        tenant_id=tenant.id,
        parent_id=ao_root.id,
        taxonomy_code="tender_prep:9001:env1",
        display_name="Env. 1 · Administratif",
        sort_order=10,
    )
    session.add(ao_env1)
    # Also add an archived permanent doc (must NOT be linked or counted)
    archived_dgi = CompanyDocument(
        tenant_id=tenant.id,
        entity_id=entity.id,
        document_type_code="attestation_fiscale",
        title="Ancienne DGI archivée",
        is_tender_specific=False,
        verification_status="confirmed",
        archived_at=date.today(),
    )
    session.add(archived_dgi)
    await session.commit()

    # Upload CNSS once into Coffre permanent (AFTER dossiers already existed!)
    fake_ocr = AsyncMock(return_value=("cnss", {"extraction_method": "stub", "confidence": 0.95}))
    with patch.object(hub_routes, "_storage", storage), patch.object(hub_routes, "extract_document_metadata", fake_ocr):
        up = await hub_routes.upload_document(
            file=UploadFile(filename="cnss_2026.pdf", file=io.BytesIO(b"%PDF-1.4 cnss")),
            document_type_code="attestation_cnss",
            title="Attestation CNSS 2026",
            entity_id=None,
            folder_id=None,
            replace_document_id=None,
            sector_code="general",
            scope_type="",
            site_id=None,
            person_id=None,
            asset_id=None,
            product_id=None,
            activity_covered=None,
            amount_mad=None,
            allow_ai_ocr=False,
            issue_date="2026-12-01",
            expiry_date=None,
            issuing_authority="CNSS",
            certificate_number="CNSS-1",
            is_tender_specific=False,
            source_portal_id=None,
            dossier_folder_id=None,
            is_signed_final=False,
            session=session,
            current_user=admin,
        )
    assert up["synced_active_dossiers_count"] == 2
    cnss_id = up["document"]["id"]

    # Confirm permanent list displays `used_in_active_dossiers_count == 2`
    items_res = await hub_routes.list_documents(
        folder_id=None, sector_code=None, document_type_code=None, entity_id=None, q=None,
        include_tender_specific=False, doc_scope="permanent", portal_id=None, session=session, current_user=admin,
    )
    assert items_res["active_dossier_count"] == 2
    cnss_row = next(d for d in items_res["documents"] if d["id"] == cnss_id)
    assert cnss_row["used_in_active_dossiers_count"] == 2

    # Confirm historical archive was NOT polluted
    ds_res = await hub_routes.list_dossiers(
        kind="all", lifecycle="all", year=None, outcome=None, q=None, include_archived=False, session=session, current_user=admin,
    )
    assert ds_res["active_dossier_count"] == 2
    by_id = {d["id"]: d for d in ds_res["dossiers"]}
    assert by_id[str(ao_root.id)]["starter_vault_ready"] == 1
    assert by_id[str(ao_root.id)]["starter_vault_total"] == 7
    assert by_id[str(bdc_root.id)]["starter_vault_ready"] == 1
    assert by_id[str(hist_root.id)]["starter_vault_ready"] == 0

    # Confirm guided checklist separates permanent Vault vs AO specific deliverables
    chk = await hub_routes.get_dossier_checklist(str(ao_root.id), session=session, current_user=admin)
    perm_map = {p["document_type_code"]: p for p in chk["permanent_injected"]}
    assert len([p for p in chk["permanent_injected"] if p["is_core"]]) == 7
    assert perm_map["attestation_cnss"]["is_linked"] is True
    assert perm_map["attestation_fiscale"]["state"] == "missing"
    spec_codes = {s["document_type_code"] for s in chk["specific_deliverables"]}
    assert {"cps_rc_signed", "cautionnement_provisoire", "technical_offer", "acte_engagement", "bpde"}.issubset(spec_codes)



@pytest.mark.asyncio
async def test_dossiers_crud_upload_routing_visibility_search_zip_and_promotion(hub_env, tmp_path):
    session, tenant, _entity = hub_env
    admin = _api_user(tenant.id, role="admin", email="admin@test.ma")
    tech = _api_user(tenant.id, role="analyst", functional_role="tech_lead", email="tech@test.ma")
    storage = VaultStorageService(base_dir=tmp_path)

    # 1. Create AO dossier (3 envelopes) + BDC dossier (flat)
    ao_res = await hub_routes.create_dossier(
        hub_routes.DossierCreatePayload(
            kind="ao",
            reference="23/2025",
            buyer_name="CHU Ibn Sina Rabat",
            year=2025,
            outcome="won",
            award_amount_mad=450000.0,
            is_historical=True,
            envelope_mode="3_env",
            notes="Lot climatisation blocs opératoires",
        ),
        session=session,
        current_user=admin,
    )
    ao_id = ao_res["dossier"]["id"]
    envelopes = {e["envelope_key"]: e["id"] for e in ao_res["dossier"]["envelopes"]}
    assert set(envelopes.keys()) == {"env1", "env2", "env3"}
    assert ao_res["dossier"]["display_name"].startswith("AO 23/2025")

    bdc_res = await hub_routes.create_dossier(
        hub_routes.DossierCreatePayload(
            kind="bdc",
            reference="14/2025",
            buyer_name="Commune Urbaine Salé",
            year=2025,
            outcome="won",
            award_amount_mad=85000.0,
            is_historical=True,
        ),
        session=session,
        current_user=admin,
    )
    bdc_id = bdc_res["dossier"]["id"]
    assert bdc_res["dossier"]["envelopes"] == []

    # 2. List & filter dossiers
    all_ds = await hub_routes.list_dossiers(kind="all", lifecycle="all", year=None, outcome=None, q=None, include_archived=False, session=session, current_user=admin)
    assert len(all_ds["dossiers"]) == 2
    ao_only = await hub_routes.list_dossiers(kind="ao", lifecycle="historical", year=2025, outcome="won", q="chu ibn", include_archived=False, session=session, current_user=admin)
    assert [d["id"] for d in ao_only["dossiers"]] == [ao_id]

    # 3. Update dossier metadata
    upd = await hub_routes.update_dossier(
        ao_id,
        hub_routes.DossierUpdatePayload(buyer_name="CHU Ibn Sina — Rabat", notes="PV signé archivé"),
        session=session,
        current_user=admin,
    )
    assert "CHU Ibn Sina — Rabat" in upd["folder"]["display_name"]

    # 4. Upload docs into AO dossier (auto-routed to env2 & env3) + BDC flat
    fake_ocr = AsyncMock(return_value=("texte ocr", {"extraction_method": "stub", "confidence": 0.9}))
    with patch.object(hub_routes, "_storage", storage), patch.object(hub_routes, "extract_document_metadata", fake_ocr):
        pv_up = await hub_routes.upload_document(
            file=UploadFile(filename="pv_reception.pdf", file=io.BytesIO(b"%PDF-1.4 pv content")),
            document_type_code="pv_reception_provisoire",
            title="PV Réception CHU 23/2025",
            entity_id=None,
            folder_id=None,
            replace_document_id=None,
            sector_code="it_telecom",
            scope_type="",
            site_id=None,
            person_id=None,
            asset_id=None,
            product_id=None,
            activity_covered="Maintenance CVC",
            amount_mad=450000.0,
            allow_ai_ocr=False,
            issue_date="2025-11-10",
            expiry_date=None,
            issuing_authority="CHU Ibn Sina",
            certificate_number="PV-23-2025",
            is_tender_specific=True,
            source_portal_id=None,
            dossier_folder_id=ao_id,
            is_signed_final=True,
            session=session,
            current_user=admin,
        )
        assert envelopes["env2"] in pv_up["document"]["folder_ids"]
        assert pv_up["document"]["metadata_json"]["is_signed_final"] is True
        assert pv_up["document"]["metadata_json"]["source_reference"] == "23/2025"
        pv_id = pv_up["document"]["id"]

        fin_up = await hub_routes.upload_document(
            file=UploadFile(filename="offre_fin.pdf", file=io.BytesIO(b"%PDF-1.4 fin content")),
            document_type_code="offre_financiere_signee",
            title="Offre financière signée 23/2025",
            entity_id=None,
            folder_id=None,
            replace_document_id=None,
            sector_code="it_telecom",
            scope_type="",
            site_id=None,
            person_id=None,
            asset_id=None,
            product_id=None,
            activity_covered=None,
            amount_mad=450000.0,
            allow_ai_ocr=False,
            issue_date="2025-05-01",
            expiry_date=None,
            issuing_authority="Test Co SARL",
            certificate_number="FIN-23-2025",
            is_tender_specific=True,
            source_portal_id=None,
            dossier_folder_id=ao_id,
            is_signed_final=True,
            session=session,
            current_user=admin,
        )
        assert envelopes["env3"] in fin_up["document"]["folder_ids"]

        bc_up = await hub_routes.upload_document(
            file=UploadFile(filename="bc_14.pdf", file=io.BytesIO(b"%PDF-1.4 bc content")),
            document_type_code="bon_commande_signe",
            title="BC signé 14/2025",
            entity_id=None,
            folder_id=None,
            replace_document_id=None,
            sector_code=None,
            scope_type="",
            site_id=None,
            person_id=None,
            asset_id=None,
            product_id=None,
            activity_covered=None,
            amount_mad=85000.0,
            allow_ai_ocr=False,
            issue_date="2025-03-10",
            expiry_date=None,
            issuing_authority="Commune Salé",
            certificate_number="BC-14-2025",
            is_tender_specific=True,
            source_portal_id=None,
            dossier_folder_id=bdc_id,
            is_signed_final=True,
            session=session,
            current_user=admin,
        )
        assert bdc_id in bc_up["document"]["folder_ids"]

    # 5. Folder counts roll up child envelopes onto AO root
    fld_res = await hub_routes.list_folders(include_archived=False, session=session, current_user=admin)
    ao_fld_row = next(f for f in fld_res["folders"] if f["id"] == ao_id)
    assert ao_fld_row["document_count"] == 2
    assert ao_fld_row["tender_specific_count"] == 2
    assert ao_fld_row["reusable_count"] == 0
    assert ao_fld_row["is_dossier_root"] is True

    # 6. Visibility fix: default permanent list hides tender-specific docs; clicking AO root returns both child-envelope docs!
    perm_items = await hub_routes.list_documents(
        folder_id=None, sector_code=None, document_type_code=None, entity_id=None, q=None,
        include_tender_specific=False, doc_scope=None, portal_id=None, session=session, current_user=admin,
    )
    assert perm_items["documents"] == []

    ao_items = await hub_routes.list_documents(
        folder_id=ao_id, sector_code=None, document_type_code=None, entity_id=None, q=None,
        include_tender_specific=False, doc_scope=None, portal_id=None, session=session, current_user=admin,
    )
    assert {d["id"] for d in ao_items["documents"]} == {pv_id, fin_up["document"]["id"]}

    # 7. Expanded search matches dossier buyer_name & reference
    q_buyer = await hub_routes.list_documents(
        folder_id=None, sector_code=None, document_type_code=None, entity_id=None, q="ibn sina",
        include_tender_specific=False, doc_scope="all", portal_id=None, session=session, current_user=admin,
    )
    assert len(q_buyer["documents"]) == 2
    q_ref = await hub_routes.list_documents(
        folder_id=None, sector_code=None, document_type_code=None, entity_id=None, q="14/2025",
        include_tender_specific=False, doc_scope="dossier", portal_id=None, session=session, current_user=admin,
    )
    assert [d["id"] for d in q_ref["documents"]] == [bc_up["document"]["id"]]

    # 8. Readiness engine MUST ignore historical tender-specific docs
    readiness = await compute_company_readiness(session, tenant.id, today=date(2026, 6, 1))
    assert readiness["counts"]["total_documents"] == 0

    # 9. Pack ZIP respects envelope layout AND RBAC sensitivity!
    with patch.object(hub_routes, "_storage", storage):
        admin_zip = await hub_routes.export_dossier_folder_pack_zip(ao_id, session=session, current_user=admin)
        with zipfile.ZipFile(io.BytesIO(admin_zip.body)) as zf:
            names = set(zf.namelist())
            assert "Env_2_Technique/pv_reception.pdf" in names
            assert "Env_3_Financier/offre_fin.pdf" in names
            manifest = json.loads(zf.read("00_manifeste.json").decode("utf-8"))
            assert manifest["files_count"] == 2
            assert manifest["restricted_omitted_count"] == 0

        # tech_lead CANNOT see financial_legal docs (offre_financiere_signee omitted!)
        tech_zip = await hub_routes.export_dossier_folder_pack_zip(ao_id, session=session, current_user=tech)
        with zipfile.ZipFile(io.BytesIO(tech_zip.body)) as zf:
            names = set(zf.namelist())
            assert "Env_2_Technique/pv_reception.pdf" in names
            assert "Env_3_Financier/offre_fin.pdf" not in names
            manifest = json.loads(zf.read("00_manifeste.json").decode("utf-8"))
            assert manifest["files_count"] == 1
            assert manifest["restricted_omitted_count"] == 1

    # 10. Promote PV de réception to reusable permanent reference (links into technical_references while keeping env2 archive link!)
    promo = await hub_routes.update_document_metadata(
        pv_id,
        hub_routes.DocumentUpdatePayload(is_tender_specific=False),
        session=session,
        current_user=admin,
    )
    assert promo["document"]["is_tender_specific"] is False
    assert envelopes["env2"] in promo["document"]["folder_ids"]
    perm_after = await hub_routes.list_documents(
        folder_id=None, sector_code=None, document_type_code=None, entity_id=None, q=None,
        include_tender_specific=False, doc_scope="permanent", portal_id=None, session=session, current_user=admin,
    )
    assert [d["id"] for d in perm_after["documents"]] == [pv_id]
    readiness_after = await compute_company_readiness(session, tenant.id, today=date(2026, 6, 1))
    assert readiness_after["counts"]["total_documents"] == 1

    # Confirm non-existent dossier returns 404
    with pytest.raises(HTTPException) as exc_info:
        await hub_routes.export_dossier_folder_pack_zip(str(uuid.uuid4()), session=session, current_user=admin)
    assert exc_info.value.status_code == 404
