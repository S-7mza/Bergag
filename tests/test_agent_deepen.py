"""Unit tests for Moustachar AI Deepen & Re-execute ('Approfondir') engine."""

from types import SimpleNamespace
import uuid

from src.engine.agent.deepen import (
    build_deepen_instructions,
    compute_deepen_delta,
    detect_material_gaps,
    is_deepen_request,
    resolve_deepen_model,
)
from src.engine.agent.orchestrator import _serialize_message


def test_is_deepen_request_matches_multilingual_triggers():
    assert is_deepen_request("Approfondis cette réponse") is True
    assert is_deepen_request("Va plus loin sur les risques") is True
    assert is_deepen_request("Je ne suis pas satisfait de cette analyse") is True
    assert is_deepen_request("Please go deeper on pricing") is True
    assert is_deepen_request("bghit tefsil aktar") is True
    assert is_deepen_request("تعمق أكثر في الشروط") is True

    # Normal questions must NOT auto-trigger deepen mode
    assert is_deepen_request("Quelle est la date limite de ce BDC ?") is False
    assert is_deepen_request("Quel est le prix moyen du matériel IT ?") is False
    assert is_deepen_request("Liste les concurrents de DISWAY") is False


def test_detect_material_gaps_finds_missing_primary_sources():
    digest_only = [{"source_type": "v3_section", "source_ref": "v3:123:digest"}]
    gaps = detect_material_gaps(
        digest_only,
        has_portal_id=True,
        intent="pricing",
        original_request="Est-ce que la marge est bonne sur cet AO ?",
    )
    ids = {g["id"] for g in gaps}
    assert "dce_primary_sources" in ids
    assert "radar_comparables" in ids
    assert "law_decree_2_22_431" in ids
    assert "pricing_calculations" in ids

    # Once DCE + Radar + Law + Calc are cited, those gaps disappear
    grounded = [
        {"source_type": "dce", "source_ref": "dce:123:rc:p2"},
        {"source_type": "radar", "source_ref": "radar:ao:456"},
        {"source_type": "law", "source_ref": "law:2-22-431:art44"},
        {"source_type": "calc", "source_ref": "calc:123:oab"},
    ]
    gaps_after = detect_material_gaps(
        grounded,
        has_portal_id=True,
        intent="pricing",
        original_request="Est-ce que la marge est bonne sur cet AO ?",
    )
    assert gaps_after == []


def test_resolve_deepen_model_escalates_flash_lite():
    # R2: documented config-driven default (gemini-3.5-flash), no hardcoded retired gemini-2.5-flash
    assert resolve_deepen_model({}, "gemini-2.5-flash-lite") == "gemini-3.5-flash"
    assert resolve_deepen_model({}, "gemini-3.5-flash-lite") == "gemini-3.5-flash"
    assert resolve_deepen_model({"agent_deepen_model": "gemini-2.5-pro"}, "gemini-2.5-flash-lite") == "gemini-2.5-pro"


def test_compute_deepen_delta_outcomes_are_objective():
    prev = [{"source_type": "v3_section", "source_ref": "v3:1:digest"}]
    gaps = [{"id": "dce_primary_sources", "label": "Pièces DCE", "tools": ["search_offer_documents"], "source_type": "dce"}]

    # 1) New primary citation -> materially_improved
    d_mat = compute_deepen_delta(
        prev,
        prev + [{"source_type": "dce", "source_ref": "dce:1:cps:p4"}],
        missing_gaps=gaps,
        tools_executed=["search_offer_documents"],
        target_message_id="m-1",
        escalated_model="gemini-2.5-flash",
    )
    assert d_mat["outcome"] == "materially_improved"
    assert d_mat["new_primary_citations"] == 1
    assert "Pièces DCE / OCR" in d_mat["new_source_labels"]
    assert d_mat["gaps_addressed_count"] == 1

    # 2) Same citations, tool ran (no new evidence) -> honest no_new_evidence (R3)
    d_same = compute_deepen_delta(
        prev,
        prev,
        missing_gaps=gaps,
        tools_executed=["run_validator_review"],
    )
    assert d_same["outcome"] == "no_new_evidence"

    # 2b) New distinct primary ref, no listed gap closed -> precision_improved
    d_prec = compute_deepen_delta(
        prev,
        prev + [{"source_type": "law", "source_ref": "law:decree:art91"}],
        missing_gaps=gaps,
        tools_executed=["search_law"],
    )
    assert d_prec["outcome"] == "precision_improved"

    # 3) Nothing new retrieved -> honest no_new_evidence
    d_none = compute_deepen_delta(
        prev,
        prev,
        missing_gaps=gaps,
        tools_executed=[],
    )
    assert d_none["outcome"] == "no_new_evidence"
    assert len(d_none["limitations"]) >= 1


def test_build_deepen_instructions_no_internal_tool_leaks():
    txt = build_deepen_instructions(
        original_request="Puis-je soumissionner à cet AO ?",
        previous_answer="Oui, cela semble intéressant.",
        user_feedback="Approfondir cette réponse",
        missing_gaps=[{"id": "dce_primary_sources", "label": "Pièces originales DCE / OCR non consultées"}],
        language="fr",
    )
    assert "Puis-je soumissionner à cet AO ?" in txt
    assert "Pièces originales DCE / OCR non consultées" in txt
    assert "search_offer_documents" not in txt
    assert "find_similar_offers_and_awards" not in txt


def test_serialize_message_exposes_deepen_meta():
    msg = SimpleNamespace(
        id=uuid.uuid4(),
        thread_id=uuid.uuid4(),
        role="assistant",
        content="Analyse approfondie.",
        language="fr",
        script="latin",
        viewport_hint="desktop",
        status="done",
        error_code=None,
        model="gemini-2.5-flash",
        prompt_version="v1",
        input_tokens=100,
        output_tokens=200,
        thinking_tokens=0,
        cost_usd=0.001,
        latency_ms=1200,
        created_at=None,
        gate_json={"_deepen": {"outcome": "materially_improved", "new_primary_citations": 2}},
    )
    ser = _serialize_message(msg)
    assert ser is not None
    assert ser["deepen_meta"]["outcome"] == "materially_improved"
    assert ser["deepen_meta"]["new_primary_citations"] == 2


def test_build_deepen_instructions_locks_non_french_language_and_script():
    en_txt = build_deepen_instructions(
        original_request="Should we bid on this tender?",
        previous_answer="Yes, margins look attractive.",
        user_feedback="Approfondir cette réponse",
        missing_gaps=[{"id": "dce_primary_sources", "label": "Pièces originales DCE / OCR non consultées"}],
        language="en",
        script="latin",
    )
    assert "EXCLUSIVELY in English" in en_txt
    assert "do NOT switch to French" in en_txt
    assert "STRICT LANGUAGE LOCK" in en_txt

    ar_txt = build_deepen_instructions(
        original_request="هل يجب المشاركة في هذه الصفقة؟",
        previous_answer="نعم، تبدو فرصة مناسبة.",
        user_feedback="Approfondir cette réponse",
        missing_gaps=[],
        language="ar",
        script="arabic",
    )
    assert "Modern Standard Arabic" in ar_txt
    assert "do NOT switch to French" in ar_txt

    dz_lat = build_deepen_instructions(
        original_request="wach ncharko f had marché?",
        previous_answer="ah kayn forsa mzyana",
        user_feedback="Approfondir cette réponse",
        missing_gaps=[],
        language="darija",
        script="latin",
    )
    assert "Arabizi ONLY" in dz_lat
    assert "zero Arabic characters" in dz_lat

    dz_ar = build_deepen_instructions(
        original_request="واش نشاركو فهاد الصفقة؟",
        previous_answer="آه كاينة فرصة مزيانة",
        user_feedback="Approfondir cette réponse",
        missing_gaps=[],
        language="darija",
        script="arabic",
    )
    assert "الدارجة المغربية بالحروف العربية" in dz_ar


def test_deepen_preserves_previous_language_script_and_intent_on_fr_trigger():
    import asyncio
    from src.engine.agent.orchestrator import run_agent_turn
    from src.models.agent import AgentMessage, AgentThread
    from src.models import DBUser, Tenant
    from tests.test_agent_runtime_api import _make_session

    async def _run():
        engine, session = _make_session()
        try:
            tenant = Tenant(id=uuid.uuid4(), slug="test-deepen", company_name="Test Maroc SARL")
            user = DBUser(
                email="tester@bergag.ma",
                username="tester_deepen",
                password_hash="hash",
                full_name="Tester",
                role="admin",
                tenant_id=tenant.id,
            )
            session.add_all([tenant, user])
            await session.flush()
            thread = AgentThread(
                tenant_id=tenant.id,
                user_id=user.id,
                portal_id=420447,
                title="English pricing thread",
                active_language="en",
                message_count=2,
            )
            session.add(thread)
            await session.flush()
            prev_user = AgentMessage(
                thread_id=thread.id,
                tenant_id=tenant.id,
                user_id=user.id,
                role="user",
                content="Is the margin good on this IT tender?",
                language="en",
                script="latin",
                status="done",
                gate_json={"scope": "in", "intent": "pricing", "language": "en", "script": "latin"},
            )
            prev_asst = AgentMessage(
                thread_id=thread.id,
                tenant_id=tenant.id,
                user_id=user.id,
                role="assistant",
                content="Initial estimate: looks viable based on the summary digest, but DCE pricing lines were not checked yet.",
                language="en",
                script="latin",
                status="done",
                gate_json={"scope": "in", "intent": "pricing", "language": "en", "script": "latin"},
            )
            session.add_all([prev_user, prev_asst])
            await session.flush()
            prev_asst_id = prev_asst.id
            await session.commit()

            captured = {}

            async def _fake_llm(**kwargs):
                captured["system_instruction"] = kwargs.get("system_prompt") or kwargs.get("system_instruction") or ""
                return {
                    "text": "Deeper analysis in English: checked pricing thresholds and comparables.",
                    "model": "gemini-2.5-flash",
                    "input_tokens": 100,
                    "output_tokens": 40,
                    "citations": [],
                }

            res = await run_agent_turn(
                session,
                thread=thread,
                user=user,
                tenant_id=tenant.id,
                user_message="Approfondir cette réponse",
                deepen_target_message_id=prev_asst_id,
                deepen_mode=True,
                llm_fn=_fake_llm,
            )

            assert res["user_message"]["language"] == "en"
            assert res["assistant_message"]["language"] == "en"
            assert res["assistant_message"]["script"] == "latin"
            assert thread.active_language == "en"
            assert "EXCLUSIVELY in English" in captured["system_instruction"]
            assert "LANGUAGE & VOICE — ENGLISH" in captured["system_instruction"]
            assert res["assistant_message"]["deepen_meta"] is not None
            # Verify the original pricing intent/trend was preserved instead of being reset to offer_qa
            from sqlalchemy import select
            db_user_msg = (
                await session.execute(select(AgentMessage).where(AgentMessage.id == uuid.UUID(res["user_message"]["id"])))
            ).scalar_one()
            assert (db_user_msg.gate_json or {}).get("intent") == "pricing"
        finally:
            engine.dispose()

    asyncio.run(_run())
