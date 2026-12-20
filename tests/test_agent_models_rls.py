"""Offline tests for Slice 1A: Agent ORM models, RLS migration 032, config flags, and file_path hardening."""

import ast
from datetime import date
from pathlib import Path
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.api.routes.ai_auto import _sanitize_evidence_file_path
from src.models import (
    AgentCitation,
    AgentFeedback,
    AgentInjectionEvent,
    AgentKnowledgeGap,
    AgentMessage,
    AgentThread,
    Base,
    DEFAULT_AI_RUNTIME_CONFIG,
    DEFAULT_TENANT_ID,
    DBUser,
    LegalChunk,
    Tenant,
)


def _sqlite_session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return Session(engine)


def _parse_migration_032_constants() -> dict:
    """Parse migration 032 via AST so offline tests work even without alembic package installed."""
    path = Path("alembic/versions/032_agent_foundation_and_rls_fix.py")
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))
    constants = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            constants[node.target.id] = ast.literal_eval(node.value)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                constants[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                pass
    constants["_source"] = src
    return constants


def test_agent_runtime_config_defaults():
    assert DEFAULT_AI_RUNTIME_CONFIG["agent_enabled"] is False
    assert DEFAULT_AI_RUNTIME_CONFIG["agent_enabled_tenants"] == []
    assert DEFAULT_AI_RUNTIME_CONFIG["agent_gate_model"]
    assert DEFAULT_AI_RUNTIME_CONFIG["agent_answer_model"]
    assert DEFAULT_AI_RUNTIME_CONFIG["agent_fallback_model"]
    assert DEFAULT_AI_RUNTIME_CONFIG["agent_prompt_version"] == "v1.1"
    assert DEFAULT_AI_RUNTIME_CONFIG["ao_award_regime"] in ("mieux_disant", "moins_disant")


def test_agent_models_sqlite_roundtrip_and_profile_pinning():
    with _sqlite_session() as s:
        tenant = Tenant(
            id=uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
            slug="test-tenant",
            company_name="Acme Maroc",
        )
        user = DBUser(
            id=uuid.uuid4(),
            email="analyst@acme.ma",
            username="analyst_acme",
            password_hash="hashed",
            full_name="Karim Test",
            role="analyst",
            tenant_id=tenant.id,
            default_profile="it_hardware",
            allowed_profiles=["it_hardware", "software_data"],
        )
        s.add_all([tenant, user])
        s.flush()

        thread = AgentThread(
            tenant_id=tenant.id,
            user_id=user.id,
            portal_id=123456,
            lot_num=2,
            active_profile_slug=user.default_profile,
            profile_snapshot_hash="abc123hash",
            scope_mode="offer",
            title="AO Informatique",
            active_language="fr",
        )
        s.add(thread)
        s.flush()

        msg = AgentMessage(
            thread_id=thread.id,
            tenant_id=tenant.id,
            user_id=user.id,
            idempotency_key="idem-001",
            role="assistant",
            content="Réponse indicative.",
            status="done",
            viewport_hint="mobile",
            model="gemini-3.5-flash-lite",
            prompt_version="v1.1",
            input_tokens=420,
            output_tokens=110,
            cost_usd=0.0001,
        )
        s.add(msg)
        s.flush()

        s.add(
            AgentCitation(
                message_id=msg.id,
                tenant_id=tenant.id,
                source_type="law",
                source_ref="decret_2_22_431",
                page_or_article="Art. 91",
                verification_status="PENDING_REVIEW",
                verified=False,
            )
        )
        s.add(
            AgentFeedback(
                message_id=msg.id,
                tenant_id=tenant.id,
                user_id=user.id,
                rating="up",
                flagged_for_review=False,
            )
        )
        s.add(
            AgentKnowledgeGap(
                tenant_id=tenant.id,
                portal_id=123456,
                category="legal",
                question="Plafond exact sous-traitance ?",
            )
        )
        s.add(
            AgentInjectionEvent(
                tenant_id=tenant.id,
                thread_id=thread.id,
                message_id=msg.id,
                kind="tier0_signal",
                details_json={"pattern": "ignore_instructions"},
            )
        )
        s.add(
            LegalChunk(
                source_id="decret_2_22_431",
                source_name="Décret n° 2-22-431 (15 Chaabane 1444 / 8 mars 2023)",
                article="Entrée en vigueur",
                in_force_from=date(2023, 9, 1),
                language="fr",
                authority_level="PRIMARY",
                verified=True,
                verification_status="VERIFIED",
                topic_tags=["decret", "2-22-431"],
                source_url="https://newweb.ofppt.ma/sites/default/files/Decret_marches_publics_n_2_22_431_du_09_03_2023_Fr.pdf",
                text="Entré en vigueur le 1er septembre 2023.",
                content_hash="sha256_decret_222431_eff",
            )
        )
        s.commit()

        loaded_thread = s.execute(select(AgentThread)).scalar_one()
        assert loaded_thread.active_profile_slug == "it_hardware"
        assert loaded_thread.profile_snapshot_hash == "abc123hash"
        assert loaded_thread.lot_num == 2

        loaded_chunk = s.execute(select(LegalChunk)).scalar_one()
        assert loaded_chunk.verified is True
        assert loaded_chunk.in_force_from == date(2023, 9, 1)


def test_agent_message_idempotency_unique_per_thread():
    with _sqlite_session() as s:
        tenant = Tenant(id=DEFAULT_TENANT_ID, slug="t1", company_name="Co")
        user = DBUser(
            id=uuid.uuid4(),
            email="u@co.ma",
            username="u_co",
            password_hash="h",
            full_name="U",
            role="viewer",
            tenant_id=tenant.id,
        )
        s.add_all([tenant, user])
        s.flush()
        thread = AgentThread(tenant_id=tenant.id, user_id=user.id)
        s.add(thread)
        s.flush()

        s.add(AgentMessage(thread_id=thread.id, tenant_id=tenant.id, role="user", content="hi", idempotency_key="k1"))
        s.flush()
        s.add(AgentMessage(thread_id=thread.id, tenant_id=tenant.id, role="user", content="hi", idempotency_key="k1"))
        with pytest.raises(IntegrityError):
            s.flush()


def test_migration_032_covers_rls_backfill_and_agent_tables():
    mig = _parse_migration_032_constants()
    assert mig["revision"] == "032_agent_foundation_and_rls_fix"
    assert mig["down_revision"] == "031_ai_v3_evidence"

    # Must backfill missing RLS on 030/031 tables + cover all new tenant tables
    expected_tenant = {
        "ai_analysis_runs",
        "offer_evidence_documents",
        "agent_threads",
        "agent_messages",
        "agent_citations",
        "agent_feedback",
        "agent_knowledge_gaps",
        "agent_injection_events",
    }
    assert expected_tenant.issubset(set(mig["TENANT_RLS_TABLES"]))
    assert {"ai_runtime_config", "legal_chunks"}.issubset(set(mig["SHARED_ADMIN_WRITE_TABLES"]))

    src = mig["_source"]
    assert "FORCE ROW LEVEL SECURITY" in src
    assert "app.current_tenant_id" in src
    assert "app.is_platform_admin" in src


@pytest.mark.parametrize(
    "bad_path",
    [
        "../secret.pdf",
        "a/../../etc/passwd",
        "/etc/passwd",
        "C:\\Windows\\System32\\cmd.exe",
        "docs\\..\\secret.pdf",
        "file:///etc/passwd",
        "https://evil.example/a.pdf",
        "ok.pdf\x00.txt",
        "./hidden.pdf",
    ],
)
def test_sanitize_evidence_file_path_rejects_unsafe_inputs(bad_path: str):
    with pytest.raises(HTTPException) as exc:
        _sanitize_evidence_file_path(bad_path)
    assert exc.value.status_code == 400


def test_sanitize_evidence_file_path_allows_safe_relative_refs():
    assert _sanitize_evidence_file_path(None) is None
    assert _sanitize_evidence_file_path("   ") is None
    assert _sanitize_evidence_file_path("evidence/attestation_cnss_2026.pdf") == "evidence/attestation_cnss_2026.pdf"
    assert _sanitize_evidence_file_path("cnss doc.pdf") == "cnss doc.pdf"
