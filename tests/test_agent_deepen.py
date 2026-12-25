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
    assert resolve_deepen_model({}, "gemini-2.5-flash-lite") == "gemini-2.5-flash"
    assert resolve_deepen_model({}, "gemini-2.5-flash") == "gemini-2.5-flash"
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

    # 2) Same citations, tool ran -> precision_improved
    d_prec = compute_deepen_delta(
        prev,
        prev,
        missing_gaps=gaps,
        tools_executed=["run_validator_review"],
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
