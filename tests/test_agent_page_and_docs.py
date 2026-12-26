"""Tests for page-aware Agent Chat, AO vs BDC follow-ups, Documents Hub tools & deep-links."""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
import uuid

import pytest

from src.engine.agent.documents_tools import (
    QueryCompanyDocumentsArgs,
    RenewalGuideArgs,
    build_documents_deep_link,
    normalize_doc_type_alias,
    tool_get_document_renewal_guide,
    tool_query_company_documents,
)
from src.engine.agent.gate import evaluate_tier0
from src.engine.agent.live_voice import LIVE_VOICE_ALLOWED_TOOLS, LIVE_VOICE_CORE_TOOLS
from src.engine.agent.orchestrator import build_contextual_followups
from src.engine.agent.radar_context import format_radar_context_for_prompt, parse_radar_page_context
from src.engine.agent.tools import (
    TOOL_REGISTRY,
    NavigateToPageArgs,
    ToolContext,
    _tool_navigate_to_page,
    build_tool_schemas,
)
from src.models import Tenant
from src.models.documents_hub import CompanyDocument, CompanyEntity, DocFolder, DocFolderLink
from tests.test_agent_runtime_api import _make_session


def test_tier0_routes_documents_and_renewal_questions():
    assert evaluate_tier0("When does my CNSS expire?").intent == "documents_qa"
    assert evaluate_tier0("I want to update my CNSS document").intent == "documents_qa"
    assert evaluate_tier0("Comment renouveler Barid eSign ?").intent == "documents_qa"
    assert evaluate_tier0("متى تنتهي صلاحية شهادة CNSS؟").intent == "documents_qa"


def test_page_context_parses_documents_pipeline_prep_settings():
    d = parse_radar_page_context("/documents?tab=vault&folder=tax_social&doc=attestation_cnss&action=upload")
    assert d["page_kind"] == "documents"
    assert d["tab"] == "vault"
    assert d["folder"] == "tax_social"
    assert d["doc"] == "attestation_cnss"
    assert d["action"] == "upload"
    assert "query_company_documents" in format_radar_context_for_prompt(d)

    p = parse_radar_page_context("/pipeline")
    assert p["page_kind"] == "pipeline"
    prep = parse_radar_page_context("/dossier/420447/preparer")
    assert prep["page_kind"] == "preparation"
    sett = parse_radar_page_context("/tuner")
    assert sett["page_kind"] == "settings"


def test_ao_vs_bdc_vs_documents_followups_never_leak_art91_on_ao_or_vault():
    ao_chips = build_contextual_followups(
        intent="offer_qa", language="fr", portal_id=10001022053, has_analysis=False, source_type="ao"
    )
    assert all("Art. 91" not in c for c in ao_chips), f"Art. 91 leaked on AO: {ao_chips}"

    ao_val = build_contextual_followups(
        intent="validator", language="fr", portal_id=10001022053, has_analysis=True, source_type="ao"
    )
    assert all("Art. 91" not in c for c in ao_val), f"Art. 91 leaked on AO validator: {ao_val}"

    bdc_chips = build_contextual_followups(
        intent="offer_qa", language="fr", portal_id=420447, has_analysis=True, source_type="bdc"
    )
    assert any("Art. 91" in c for c in bdc_chips)

    doc_chips = build_contextual_followups(
        intent="documents_qa", language="fr", portal_id=None, has_analysis=False, page_kind="documents"
    )
    assert any("expire" in c.lower() or "cnss" in c.lower() for c in doc_chips)
    assert all("Art. 91" not in c for c in doc_chips)

    doc_en = build_contextual_followups(
        intent="documents_qa", language="en", portal_id=None, has_analysis=False, page_kind="documents"
    )
    assert any("cnss" in c.lower() or "expire" in c.lower() for c in doc_en)


def test_tools_registered_and_live_voice_parity():
    for tname in ("query_company_documents", "get_documents_readiness_summary", "get_document_renewal_guide"):
        assert tname in TOOL_REGISTRY
        assert tname in LIVE_VOICE_ALLOWED_TOOLS
        assert tname in LIVE_VOICE_CORE_TOOLS
    schemas = build_tool_schemas(["query_company_documents", "get_document_renewal_guide", "navigate_to_page"])
    assert len(schemas) == 3


def test_alias_and_deep_link_builder():
    assert normalize_doc_type_alias("CNSS") == "attestation_cnss"
    assert normalize_doc_type_alias("barid esign") == "esign_certificate_meta"
    assert normalize_doc_type_alias("modèle 9") == "rc_modele_9"
    assert normalize_doc_type_alias("dgi") == "attestation_fiscale"
    url = build_documents_deep_link(tab="vault", folder_code="tax_social", doc_type_code="attestation_cnss", action="upload")
    assert url == "/documents?tab=vault&folder=tax_social&doc=attestation_cnss&action=upload"


@pytest.mark.asyncio
async def test_navigate_to_documents_and_query_cnss_expiry():
    engine, session = _make_session()
    try:
        tenant = Tenant(id=uuid.uuid4(), slug="docs-agent-test", company_name="Test SARL")
        session.add(tenant)
        await session.flush()
        entity = CompanyEntity(
            tenant_id=tenant.id, legal_name="Test SARL", legal_form="sarl", bidder_type="standard", is_primary=True
        )
        session.add(entity)
        await session.flush()
        folder = DocFolder(
            tenant_id=tenant.id, taxonomy_code="tax_social", display_name="Fiscalité & CNSS"
        )
        session.add(folder)
        await session.flush()
        issue = date.today() - timedelta(days=340)
        doc = CompanyDocument(
            tenant_id=tenant.id,
            entity_id=entity.id,
            document_type_code="attestation_cnss",
            title="Attestation CNSS 2026",
            issuing_authority="CNSS",
            issue_date=issue,
            validity_rule_type="max_age_from_event",
            verification_status="confirmed",
        )
        session.add(doc)
        await session.flush()
        session.add(DocFolderLink(tenant_id=tenant.id, document_id=doc.id, folder_id=folder.id))
        await session.commit()

        ctx = ToolContext(
            tenant_id=tenant.id,
            user_id=uuid.uuid4(),
            role="admin",
            allowed_profiles=["*"],
            active_profile_slug=None,
            portal_id=None,
            lot_num=None,
            session=session,
        )

        # 1) Ask about CNSS expiry
        res = await tool_query_company_documents(ctx, QueryCompanyDocumentsArgs(document_type_code="CNSS"))
        assert res["ok"] is True
        assert res["matched_count"] == 1
        d0 = res["documents"][0]
        assert d0["issue_date"] == issue.isoformat()
        assert d0["folder_code"] == "tax_social"
        assert "attestation_cnss" in d0["update_url"]

        # 2) Ask how to renew Barid eSign -> online_guide + baridesign.ma + deep-link
        guide = await tool_get_document_renewal_guide(ctx, RenewalGuideArgs(document_type_code="barid esign"))
        assert guide["ok"] is True
        assert guide["action_mode"] == "online_guide"
        assert guide["supports_docx"] is False
        assert "baridesign.ma" in (guide["portal_url"] or "")
        assert "action=upload" in guide["upload_deep_link"]

        # 3) Navigate directly from Home to update CNSS
        nav = await _tool_navigate_to_page(
            ctx,
            NavigateToPageArgs(page="documents", doc_type="CNSS", doc_action="upload"),
        )
        assert nav["ok"] is True
        assert "/documents?tab=vault" in nav["url"]
        assert "doc=attestation_cnss" in nav["url"]
        assert "action=upload" in nav["url"]

        # 4) Filter active BDC list on /app (never mis-route to /radar)
        nav_bdc = await _tool_navigate_to_page(
            ctx,
            NavigateToPageArgs(page="offers", source_type="bdc", query="maison de l'artisan"),
        )
        assert nav_bdc["ok"] is True
        assert nav_bdc["url"] == "/app?source_type=bdc&q=maison%20de%20l%27artisan"
    finally:
        engine.dispose()
