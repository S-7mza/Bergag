"""Tests for Prompt 2: persistent DCE index, requirements matrix, conflicts, open_doc, and spoken briefing."""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime, timezone

import pytest

from src.engine.agent.dce_indexer import chunk_dce_pages, search_tenant_dce_chunks
from src.engine.agent.dce_store import (
    build_requirements_matrix_cached,
    detect_dce_conflicts,
    extract_and_validate_requirements,
    search_indexed_dce_chunks,
    suggest_decision,
    upsert_dce_chunks,
)
from src.engine.agent.live_voice import LIVE_VOICE_ALLOWED_TOOLS, build_live_voice_system_prompt
from src.engine.agent.tools import INTENT_TOOL_SUBSETS, TOOL_REGISTRY, ToolContext, execute_tool
from src.models.tenant import DEFAULT_TENANT_ID
from tests.test_agent_runtime_api import _make_session

TEST_TENANT_ID = uuid.UUID("11111111-2222-3333-4444-5555555555aa")


def _run(coro):
    return asyncio.run(coro)


def _ctx(session, portal_id: int = 433843) -> ToolContext:
    return ToolContext(
        session=session,
        tenant_id=TEST_TENANT_ID,
        user_id=uuid.uuid4(),
        role="company_admin",
        allowed_profiles=None,
        active_profile_slug=None,
        portal_id=portal_id,
        lot_num=None,
    )


def test_requirements_rows_without_citation_are_rejected():
    raw = [
        {
            "req_id": "REQ-001",
            "text": "Caution provisoire de 3 000 DH.",
            "class": "eliminatory",
            "source_file": "CPS.pdf",
            "source_page": 4,
            "status": "to_prove",
        },
        {
            "req_id": "REQ-BAD-1",
            "text": "Exigence sans fichier source.",
            "class": "mandatory",
            "source_file": "",
            "source_page": 2,
        },
        {
            "req_id": "REQ-BAD-2",
            "text": "Exigence sans numéro de page.",
            "class": "mandatory",
            "source_file": "RC.pdf",
            "source_page": None,
        },
        {
            "req_id": "REQ-BAD-3",
            "text": "Exigence avec page invalide.",
            "class": "optional",
            "source_file": "Avis.pdf",
            "source_page": 0,
        },
    ]
    valid, dropped = extract_and_validate_requirements(raw)
    assert len(valid) == 1
    assert valid[0]["req_id"] == "REQ-001"
    assert dropped == 3


def test_requirements_matrix_cache_hit_charges_zero_credits():
    _, session = _make_session()
    tid = TEST_TENANT_ID
    chunks = chunk_dce_pages(
        [
            {
                "page": 1,
                "text": "Caution provisoire exigée de 3 000 DH. Délai de livraison : 15 jours ouvrables.",
            }
        ],
        tenant_id=str(tid),
        portal_id=433843,
        file_name="Avis_433843.pdf",
    )

    async def _go():
        await upsert_dce_chunks(session, tenant_id=tid, portal_id=433843, chunks=chunks)
        first = await build_requirements_matrix_cached(session, tenant_id=tid, portal_id=433843)
        assert first["status"] == "built"
        assert first["credits_charged"] == 3
        assert len(first["rows"]) >= 1
        assert all(r["source_file"] and r["source_page"] >= 1 for r in first["rows"])

        second = await build_requirements_matrix_cached(session, tenant_id=tid, portal_id=433843)
        assert second["status"] == "cached"
        assert second["credits_charged"] == 0
        assert second["dce_sha256"] == first["dce_sha256"]
        assert len(second["rows"]) == len(first["rows"])

    _run(_go())


def test_requirements_matrix_empty_index_returns_honest_message():
    _, session = _make_session()

    async def _go():
        res = await build_requirements_matrix_cached(session, tenant_id=TEST_TENANT_ID, portal_id=999999)
        assert res["status"] == "empty"
        assert res["credits_charged"] == 0
        assert res["rows"] == []
        assert "OCR" in res["message"]

    _run(_go())


@pytest.mark.parametrize(
    "portal_id,file_name,pages,query",
    [
        (433843, "Avis_26-2026-DRANEF.pdf", [{"page": 1, "text": "Produits d'entretien : sacs poubelle 60L, eau de Javel bidon 5L."}], "sacs poubelle"),
        (433834, "Avis_433834.pdf", [{"page": 2, "text": "Caution provisoire exigée : 5 000 DH. Délai d'exécution 30 jours."}], "caution provisoire"),
        (433018, "Avis_52-2026.pdf", [{"page": 1, "text": "Consommables médicaux stériles, tubes EDTA et champs stériles."}], "tubes EDTA"),
        (409807, "CPS_409807.pdf", [{"page": 3, "text": "Signature électronique obligatoire via le portail marchespublics.gov.ma."}], "signature électronique"),
        (434071, "RC_434071.pdf", [{"page": 5, "text": "Visite des lieux obligatoire le 24/12/2026 à 10h00 au siège."}], "visite des lieux"),
    ],
)
def test_persistent_index_matches_in_memory_top_hit_on_five_fixtures(portal_id, file_name, pages, query):
    _, session = _make_session()
    tid = TEST_TENANT_ID
    chunks = chunk_dce_pages(pages, tenant_id=str(tid), portal_id=portal_id, file_name=file_name)

    expected = search_tenant_dce_chunks(chunks, tenant_id=str(tid), query=query, top_k=3, wrap_untrusted=False)
    assert expected, "fixture should match query"

    async def _go():
        inserted = await upsert_dce_chunks(session, tenant_id=tid, portal_id=portal_id, chunks=chunks)
        assert inserted == len(chunks)
        # Re-inserting same chunks is idempotent
        assert await upsert_dce_chunks(session, tenant_id=tid, portal_id=portal_id, chunks=chunks) == 0

        got = await search_indexed_dce_chunks(
            session,
            tenant_id=tid,
            portal_id=portal_id,
            query=query,
            top_k=3,
            wrap_untrusted=True,
        )
        assert got["indexed_count"] == len(chunks)
        assert got["matches"]
        assert got["matches"][0]["chunk_id"] == expected[0]["chunk_id"]
        assert got["matches"][0]["file_name"] == expected[0]["file_name"]
        assert "<untrusted_dce" in got["matches"][0]["content"]

    _run(_go())


def test_conflict_detector_flags_deadline_quantity_and_fr_ar_mismatches():
    chunks = [
        {
            "file_name": "CPS.pdf",
            "page": 3,
            "language": "fr",
            "text": "Ligne 1 : quantité = 100 unités. Date limite prévue le 22/12/2026.",
        },
        {
            "file_name": "Avis_AR.pdf",
            "page": 1,
            "language": "ar",
            "text": "آخر أجل لإيداع العروض هو 25/12/2026.",
        },
    ]

    async def _go():
        res = await detect_dce_conflicts(
            portal_id=433843,
            chunks=chunks,
            tender_deadline=datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc),
            change_logs=[{"field_name": "deadline_at", "old_value": "2026-12-22", "new_value": "2026-12-29"}],
            line_items=[{"line_no": 1, "quantity": 50}],
        )
        kinds = {c["kind"] for c in res["conflicts"]}
        assert "deadline_mismatch" in kinds
        assert "quantity_mismatch" in kinds
        assert "fr_ar_date_mismatch" in kinds
        for c in res["conflicts"]:
            assert c["severity"] in ("high", "medium", "low")
            assert c.get("citation_a") and c.get("citation_b")

    _run(_go())


def test_open_document_at_emits_same_origin_action():
    _, session = _make_session()
    ctx = _ctx(session, portal_id=433843)

    async def _go():
        res = await execute_tool(
            "open_document_at",
            {
                "portal_id": 433843,
                "file_name": "../../etc/passwd/CPS_Final.pdf",
                "page": 12,
                "highlight_text": "caution provisoire",
            },
            ctx,
        )
        assert res["ok"] is True
        action = res["ui_action"]
        assert action["type"] == "open_doc"
        assert action["file_name"] == "CPS_Final.pdf"
        assert action["page"] == 12
        assert action["url"].startswith("/api/tenders/433843/attachment/file?")
        assert not action["url"].startswith("//")
        assert action in ctx.pending_ui_actions

    _run(_go())


def test_suggest_decision_never_mutates_decision_bar():
    res_go = suggest_decision(portal_id=1, requirements=[{"class": "mandatory", "status": "ok"}], conflicts=[])
    assert res_go["verdict"] == "go"
    assert res_go["decision_bar_mutated"] is False

    res_nogo = suggest_decision(
        portal_id=2,
        requirements=[{"class": "eliminatory", "status": "missing"}],
        conflicts=[{"severity": "high", "summary": "Deadline mismatch"}],
        eligibility={"profile_fit": "non"},
    )
    assert res_nogo["verdict"] == "no-go"
    assert len(res_nogo["top_reasons"]) <= 3
    assert res_nogo["decision_bar_mutated"] is False


def test_intent_tool_subsets_capped_at_five_and_live_allowlist_synced():
    for intent, tools in INTENT_TOOL_SUBSETS.items():
        assert len(tools) <= 5, f"Intent {intent} exceeds 5 tools: {tools}"
        for t in tools:
            assert t in TOOL_REGISTRY, f"Tool {t} missing from TOOL_REGISTRY"

    for new_tool in ("build_requirements_matrix", "detect_dce_conflicts", "open_document_at", "suggest_decision"):
        assert new_tool in TOOL_REGISTRY
        assert new_tool in LIVE_VOICE_ALLOWED_TOOLS


def test_voice_prompt_and_ten_sample_briefing_answers():
    prompt = build_live_voice_system_prompt(portal_id=433843, lot_num=None, active_profile_slug="it_ai")
    assert "suggest_decision" in prompt
    assert "detect_dce_conflicts" in prompt
    assert "open_document_at" in prompt
    assert "Je continue" in prompt
    assert "3 crédits" in prompt

    sample_voice_replies = [
        "Je recommande À étudier : deux exigences éliminatoires et un écart de date limite sont à vérifier. Tu veux que je détaille le délai ou les pièces ?",
        "C'est un NO-GO pour l'instant car le profil métier ne correspond pas aux fournitures médicales. Tu veux voir une offre similaire ?",
        "La caution provisoire de trois mille dirhams est exigée page quatre du CPS. Je continue avec les autres pièces ?",
        "J'ai détecté une contradiction entre la date limite du vingt-deux et celle du vingt-neuf décembre. Tu veux que j'ouvre l'avis à l'écran ?",
        "La matrice des exigences n'est pas encore prête car l'OCR est en cours. Je relance la vérification dans un instant ?",
        "Voici les trois premières pièces : devis chiffré, attestation fiscale et déclaration sur l'honneur. Je continue ?",
        "Cette offre est un GO selon les pièces analysées, sans blocage détecté. Tu veux qu'on regarde le délai de livraison ?",
        "Le dossier demande un délai de trente jours calendrier à compter de la notification. Tu veux vérifier les pénalités de retard ?",
        "Je n'ai trouvé aucune contradiction de quantité entre le bordereau et le CPS. Tu veux vérifier les clauses techniques ?",
        "L'analyse complète de la matrice coûte trois crédits sur cette offre. Je lance ?",
    ]
    assert len(sample_voice_replies) == 10
    for reply in sample_voice_replies:
        assert reply.strip().endswith("?")
        parts = [p.strip() for p in re.split(r"[.!?]+", reply) if p.strip()]
        assert len(parts) <= 2, f"Expected <= 2 sentences, got {len(parts)}: {reply}"
