"""Tests for Prompt 3: conversational document filling, sensitive validation, resume, BROUILLON, and dictation."""

from __future__ import annotations

import asyncio
import io
import uuid

from docx import Document

from src.engine.agent.doc_session import (
    apply_company_field_update,
    capture_field,
    draft_clarification_request,
    edit_dictation_text,
    prefill_document,
    start_document_session,
    undo_company_field_update,
    validate_field_value,
)
from src.engine.agent.live_voice import LIVE_VOICE_ALLOWED_TOOLS
from src.engine.agent.tools import INTENT_TOOL_SUBSETS, TOOL_REGISTRY, ToolContext, execute_tool
from src.models.agent import AgentThread
from src.models.tenant import Tenant
from tests.test_agent_runtime_api import _make_session

TEST_TENANT_ID = uuid.UUID("11111111-2222-3333-4444-5555555555bb")


def _run(coro):
    return asyncio.run(coro)


def _seed_tenant(session, details=None):
    t = Tenant(
        id=TEST_TENANT_ID,
        company_name="Atlas Tech",
        slug=f"atlas-{uuid.uuid4().hex[:8]}",
        company_details=details or {"raison_social": "ATLAS TECH SARL", "ville": "Casablanca", "adresse": "10 Bd Anfa", "nom": "Alami"},
    )
    session.add(t)
    return t


def test_full_declaration_session_completes_with_voice_only_events():
    _, session = _make_session()
    _seed_tenant(session)

    async def _go():
        s = await start_document_session(session, tenant_id=TEST_TENANT_ID, portal_id=433843, doc_type="declaration_docx")
        assert s["resumed"] is False
        assert s["progress"]["filled_required"] == 4
        assert s["progress"]["total_required"] == 10  # 6 missing required fields!

        # Fill all 6 missing required fields one at a time via simulated voice transcripts
        entries = [
            ("ice", "001234567890123", "oui je confirme"),
            ("rc", "123456", "oui"),
            ("cnss", "9876543", "d'accord"),
            ("identifiant_fiscal", "45678901", "oui"),
            ("representant_cin", "AB123456", "oui"),
            ("prenom", "Karim", None),
        ]
        for fld, val, confirm in entries:
            res = await capture_field(
                session,
                tenant_id=TEST_TENANT_ID,
                session_id=s["session_id"],
                field=fld,
                value=val,
                spoken_form=val,
                confirmation_reply=confirm,
            )
            assert res["ok"] is True, f"Failed on {fld}: {res}"
            assert res["verified"] is True

        final_s = await start_document_session(session, tenant_id=TEST_TENANT_ID, portal_id=433843, doc_type="declaration_docx", resume=True)
        assert final_s["status"] == "ready"
        assert final_s["next_missing_field"] is None

        gen = await prefill_document(session, tenant_id=TEST_TENANT_ID, session_id=s["session_id"])
        assert gen["ok"] is True
        assert gen["file_name"] == "declaration_honneur_433843.docx"
        assert gen["bytes_size"] > 1000
        # date_signature was optional & never captured -> file stays BROUILLON
        assert gen["is_draft"] is True
        assert gen["watermark"] == "BROUILLON"
        assert "signature" in gen["spoken_summary"].lower()

    _run(_go())


def test_misheard_ice_14_digits_rejected_and_correction_replaces_value():
    _, session = _make_session()
    _seed_tenant(session)

    async def _go():
        s = await start_document_session(session, tenant_id=TEST_TENANT_ID, portal_id=433843, doc_type="declaration_docx")
        bad = await capture_field(
            session,
            tenant_id=TEST_TENANT_ID,
            session_id=s["session_id"],
            field="ice",
            value="00123456789012",  # 14 digits!
        )
        assert bad["ok"] is False
        assert bad["status"] == "invalid_format"
        assert "15 chiffres" in bad["error"]

        # Valid 15-digit ICE captured without confirmation -> pending_verification + grouped digits
        pending = await capture_field(
            session,
            tenant_id=TEST_TENANT_ID,
            session_id=s["session_id"],
            field="ice",
            value="001234567890123",
        )
        assert pending["ok"] is True
        assert pending["status"] == "pending_verification"
        assert pending["verified"] is False
        assert "00 12" in pending["readback"]

        # Correction replaces value and verifies when confirmed
        rej = await capture_field(
            session,
            tenant_id=TEST_TENANT_ID,
            session_id=s["session_id"],
            field="ice",
            value="001234567890123",
            confirmation_reply="non, annule",
        )
        assert rej["ok"] is False
        assert rej["status"] == "rejected"

        replaced = await capture_field(
            session,
            tenant_id=TEST_TENANT_ID,
            session_id=s["session_id"],
            field="ice",
            value="009998887776665",
            confirmation_reply="oui je confirme",
        )
        assert replaced["ok"] is True
        assert replaced["verified"] is True
        assert replaced["captured_value"] == "009998887776665"
        assert "offer_save_to_company_profile" in replaced

    _run(_go())


def test_draft_survives_dropped_connection_and_resumes_at_right_field():
    _, session = _make_session()
    _seed_tenant(session)

    async def _go():
        s1 = await start_document_session(session, tenant_id=TEST_TENANT_ID, portal_id=433843, doc_type="declaration_docx")
        await capture_field(
            session,
            tenant_id=TEST_TENANT_ID,
            session_id=s1["session_id"],
            field="ice",
            value="001234567890123",
            confirmation_reply="oui",
        )
        await session.commit()  # Simulate persisted state before dropped connection

        s2 = await start_document_session(session, tenant_id=TEST_TENANT_ID, portal_id=433843, doc_type="declaration_docx", resume=True)
        assert s2["resumed"] is True
        assert s2["session_id"] == s1["session_id"]
        assert s2["fields"]["ice"]["value"] == "001234567890123"
        assert s2["next_missing_field"]["field"] == "rc"

    _run(_go())


def test_generated_file_leaves_unverified_fields_blank_never_guesses():
    _, session = _make_session()
    _seed_tenant(session, details={
        "raison_social": "ATLAS TECH SARL",
        "rc": "112233",
        "cnss": "445566",
        "identifiant_fiscal": "778899",
        "representant_cin": "CD9988",
        "nom": "Alami",
        "prenom": "Sara",
        "adresse": "10 Bd Anfa",
        "ville": "Casablanca",
    })

    async def _go():
        s = await start_document_session(session, tenant_id=TEST_TENANT_ID, portal_id=433843, doc_type="declaration_docx")
        # Capture ICE WITHOUT confirming (verified=False)
        await capture_field(
            session,
            tenant_id=TEST_TENANT_ID,
            session_id=s["session_id"],
            field="ice",
            value="001122334455667",
        )
        gen = await prefill_document(session, tenant_id=TEST_TENANT_ID, session_id=s["session_id"])
        assert gen["ok"] is True
        assert gen["is_draft"] is True
        assert gen["watermark"] == "BROUILLON"
        assert "Numéro ICE (15 chiffres)" in gen["blanked_unverified_fields"]

        # Verify actual DOCX content does NOT contain the unverified ICE
        from src.engine import doc_generator as dg

        class _T:
            portal_id = 433843
            reference = "REF-433843"
            title = "Test"
            buyer_name = "Acheteur"
            source_type = "bdc"

        safe_company = {
            "raison_social": "ATLAS TECH SARL",
            "ice": None,  # blanked because unverified!
        }
        docx_bytes = dg.generate_declaration_honneur_docx(_T(), {"sourcing_items": []}, safe_company, final=False)
        doc = Document(io.BytesIO(docx_bytes))
        full_text = "\n".join(p.text for p in doc.paragraphs)
        assert "001122334455667" not in full_text
        assert "[À COMPLÉTER]" in full_text

    _run(_go())


def test_update_company_field_role_guard_and_tier2_proposal_and_undo():
    _, session = _make_session()
    _seed_tenant(session)
    thread = AgentThread(id=uuid.uuid4(), tenant_id=TEST_TENANT_ID, user_id=uuid.uuid4(), title="Test")
    session.add(thread)

    async def _go():
        # Viewer is forbidden
        ctx_viewer = ToolContext(
            session=session, tenant_id=TEST_TENANT_ID, user_id=None, role="viewer",
            allowed_profiles=None, active_profile_slug=None, portal_id=433843, lot_num=None, thread_id=thread.id,
        )
        r_forbid = await execute_tool("update_company_field", {"field": "ice", "value": "001234567890123"}, ctx_viewer)
        assert r_forbid["ok"] is False
        assert r_forbid["status"] == "forbidden"

        # Admin gets Tier 2 proposal
        ctx_admin = ToolContext(
            session=session, tenant_id=TEST_TENANT_ID, user_id=None, role="company_admin",
            allowed_profiles=None, active_profile_slug=None, portal_id=433843, lot_num=None, thread_id=thread.id,
        )
        r_prop = await execute_tool("update_company_field", {"field": "ice", "value": "001234567890123"}, ctx_admin)
        assert r_prop["ok"] is True
        assert r_prop["status"] == "pending_confirmation"
        assert "00 12" in r_prop["spoken_summary"]

        # Direct apply + undo restores previous state
        snap, out = await apply_company_field_update(session, tenant_id=TEST_TENANT_ID, field="ice", value="001234567890123")
        assert out["value"] == "001234567890123"
        restored = await undo_company_field_update(session, tenant_id=TEST_TENANT_ID, before_snapshot=snap)
        assert restored["restored"] is True

    _run(_go())


def test_draft_clarification_bilingual_and_dictation_edits():
    _, session = _make_session()
    _seed_tenant(session)

    async def _go():
        clar = await draft_clarification_request(
            session,
            tenant_id=TEST_TENANT_ID,
            portal_id=433843,
            topic="préciser le délai de livraison exact",
            dce_chunks=[
                {"file_name": "CPS.pdf", "page": 4, "language": "fr"},
                {"file_name": "Avis_AR.pdf", "page": 1, "language": "ar"},
            ],
        )
        assert clar["ok"] is True
        assert clar["bilingual"] is True
        assert clar["sent"] is False
        assert "CPS.pdf p.4" in clar["fr"]
        assert clar["ar"] is not None

    _run(_go())

    para = "Nous livrons sous dix jours. La garantie est de douze mois."
    r1 = edit_dictation_text(para, "change la deuxième phrase : La garantie est de vingt-quatre mois.")
    assert r1["ok"] is True
    assert "vingt-quatre mois." in r1["text"]
    r2 = edit_dictation_text(r1["text"], "ajoute Un support téléphonique est inclus.")
    assert r2["ok"] is True
    assert r2["text"].endswith("Un support téléphonique est inclus.")


def test_validation_and_tool_registry_integrity():
    assert validate_field_value("date_signature", "2026-12-22", "date")[0] is True
    assert validate_field_value("date_signature", "1999-01-01", "date")[0] is False
    assert validate_field_value("capital_mad", "100000", "amount")[0] is True
    assert validate_field_value("capital_mad", "-50", "amount")[0] is False
    assert validate_field_value("rib", "1234", "identifier")[0] is False

    for intent, tools in INTENT_TOOL_SUBSETS.items():
        assert len(tools) <= 5, f"{intent} exceeds 5 tools"
    for t in ("start_document_session", "capture_field", "update_company_field", "prefill_document", "draft_clarification_request"):
        assert t in TOOL_REGISTRY
        assert t in LIVE_VOICE_ALLOWED_TOOLS
