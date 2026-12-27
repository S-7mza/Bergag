"""Offline unit tests for Mostachar v3.0 Dedicated Post-Mortem Forensics Engine."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.engine.v3.pipeline import run_v3_post_mortem_pipeline
from src.engine.v3.post_mortem import (
    PostMortemContext,
    compute_post_mortem_content_hash,
    compute_post_mortem_economics,
    is_post_mortem_eligible,
    render_post_mortem_brief_markdown,
)
from src.engine.v3.prompts import build_post_mortem_system_prompt, build_post_mortem_user_payload


def test_is_post_mortem_eligible_detection_and_override():
    open_t = SimpleNamespace(status="active")
    closed_t = SimpleNamespace(status="attribue")
    cancelled_t = SimpleNamespace(status="Annulé")
    awarded_outcome = SimpleNamespace(outcome_status="attribue", awarded_amount_ttc=120000.0)

    assert is_post_mortem_eligible(open_t) is False
    assert is_post_mortem_eligible(closed_t) is True
    assert is_post_mortem_eligible(cancelled_t) is True
    assert is_post_mortem_eligible(open_t, awarded_outcome) is True
    assert is_post_mortem_eligible(open_t, explicit_mode="post_mortem") is True
    assert is_post_mortem_eligible(closed_t, explicit_mode="pre_bid") is False


def test_post_mortem_content_hash_is_isolated():
    h1 = compute_post_mortem_content_hash(436726, "attribue", "ACME SARL", 120000.0, 80000.0, "abc")
    h2 = compute_post_mortem_content_hash(436726, "attribue", "ACME SARL", 120000.0, 90000.0, "abc")
    assert h1.startswith("pm_")
    assert h1 != h2


def test_3point_sensitivity_separates_gross_margin_and_markup():
    # Awarded 120,000 TTC @ 20% TVA => 100,000 HT. Our user-sourced cost = 80,000 HT.
    # Base: margin = 20,000 HT => gross margin = 20,000 / 100,000 = 20.0%, markup = 20,000 / 80,000 = 25.0%
    # -20% cost = 64,000 HT => margin = 36,000 HT => gross margin = 36.0%, markup = 56.3%
    # +20% cost = 96,000 HT => margin = 4,000 HT => gross margin = 4.0% (THIN), markup = 4.2%
    ctx = PostMortemContext(
        portal_id=1001,
        title="Fourniture PC portables",
        source_type="bdc",
        outcome_status="attribue",
        winner_name="BETA TECH",
        awarded_amount_ttc=120000.0,
        tva_rate=20.0,
        our_total_cost_ht=80000.0,
        our_recommended_bid_ttc=120000.0,
        estimation_source="user_override",
        is_priceable=True,
    )
    econ = compute_post_mortem_economics(ctx)
    assert econ.cost_reliability == "HIGH"
    assert econ.awarded_amount_ht == 100000.0
    assert len(econ.margin_sensitivity) == 3

    low, base, high = econ.margin_sensitivity
    assert low.assumed_cost_ht == 64000.0
    assert low.implied_gross_margin_pct == 36.0
    assert low.implied_markup_pct == 56.2  # round(36000/64000*100, 1) == 56.2
    assert low.band == "COMFORTABLE"

    assert base.assumed_cost_ht == 80000.0
    assert base.implied_margin_dh == 20000.0
    assert base.implied_gross_margin_pct == 20.0
    assert base.implied_markup_pct == 25.0
    assert base.band == "NORMAL"

    assert high.assumed_cost_ht == 96000.0
    assert high.implied_gross_margin_pct == 4.0
    assert high.band == "THIN"


def test_unreliable_cost_baseline_blocks_margin_sensitivity():
    # Absurd ratio (+500% markup on auto catalog) must trigger COST_BASELINE_UNRELIABLE
    ctx = PostMortemContext(
        portal_id=1002,
        title="Prestation spécifique",
        source_type="bdc",
        outcome_status="attribue",
        winner_name="GAMMA",
        awarded_amount_ttc=600000.0,
        tva_rate=20.0,
        our_total_cost_ht=50000.0,
        estimation_source="auto_catalog",
        is_priceable=True,
    )
    econ = compute_post_mortem_economics(ctx)
    assert econ.cost_reliability == "UNRELIABLE"
    assert econ.margin_sensitivity == []
    codes = {s.code for s in econ.signals}
    assert "COST_BASELINE_UNRELIABLE" in codes
    assert "EXECUTION_RISK_HYPOTHESIS" not in codes


def test_all_waterfall_signals_trigger_accurately():
    # Case A: Our cost inflated (awarded is inside P25..P75 while our floor > awarded)
    ctx_inflated = PostMortemContext(
        portal_id=1003,
        title="Impression documents",
        source_type="bdc",
        outcome_status="attribue",
        winner_name="PRINT PRO",
        awarded_amount_ttc=60000.0,  # 50,000 HT
        tva_rate=20.0,
        our_total_cost_ht=70000.0,   # floor 84,000 TTC > P75
        estimation_source="auto_catalog",
        comparable_count=6,
        comparable_p25_ttc=50000.0,
        comparable_p50_ttc=62000.0,
        comparable_p75_ttc=75000.0,
        winner_total_wins=12,
        winner_buyer_wins=4,
        buyer_total_awards=10,
        winner_buyer_win_share_pct=40.0,
        devis_received_count=9,
        has_equivalent_clause=True,
        has_strict_brand_clause=False,
    )
    econ_a = compute_post_mortem_economics(ctx_inflated)
    codes_a = {s.code for s in econ_a.signals}
    assert "POSSIBLE_OUR_COST_INFLATED" in codes_a
    assert "BUYER_INCUMBENT_ADVANTAGE" in codes_a
    assert "HIGH_COMPETITION_CROWDING" in codes_a
    assert "SPEC_EQUIVALENT_LEVERAGE" in codes_a
    assert "EXECUTION_RISK_HYPOTHESIS" in codes_a  # 50k HT < 56k (-20% cost)

    # Case B: New entrant aggressive below P25 + AO Art. 44 abnormally low (-30% on fournitures)
    ctx_ao = PostMortemContext(
        portal_id=1004,
        title="Fourniture serveurs",
        source_type="ao",
        ao_nature="fournitures",
        ao_estimation_mad=1000000.0,
        outcome_status="attribue",
        winner_name="NEWCO SARL",
        awarded_amount_ttc=700000.0,
        tva_rate=20.0,
        our_total_cost_ht=650000.0,
        estimation_source="user_override",
        comparable_count=5,
        comparable_p25_ttc=820000.0,
        comparable_p50_ttc=920000.0,
        comparable_p75_ttc=1050000.0,
        winner_total_wins=2,
    )
    econ_b = compute_post_mortem_economics(ctx_ao)
    codes_b = {s.code for s in econ_b.signals}
    assert econ_b.ao_art44_status == "ABNORMALLY_LOW"
    assert econ_b.ao_gap_vs_estimation_pct == -30.0
    assert "AO_BELOW_ART44_THRESHOLD" in codes_b
    assert "AGGRESSIVE_BELOW_P25" in codes_b
    assert "NEW_ENTRANT_REFERENCE_PLAY" in codes_b


@pytest.mark.asyncio
async def test_run_v3_post_mortem_pipeline_with_mocked_llm():
    ctx = PostMortemContext(
        portal_id=416584,
        reference="24/2026",
        title="Assistance technique",
        source_type="bdc",
        buyer_name="CITE UNIVERSITAIRE SAISS II FES",
        outcome_status="annule",
        cancellation_reason="Décision d'Annulation du Bon de Commande 24/2026",
        estimation_source="needs_source",
        is_priceable=False,
    )

    async def _fake_caller(**kwargs):
        assert "ZÉRO DÉRIVE AVANT-VENTE" in kwargs["system_instruction"]
        assert "PV de réception" in kwargs["system_instruction"]
        assert "DONNEES_POST_MORTEM_DETERMINISTES" in kwargs["user_payload"]
        return {
            "model": "gemini-3.5-flash-lite",
            "parsed": {
                "headline_verdict": {
                    "code": "NON_ATTRIBUE",
                    "label": "BDC annulé et relancé",
                    "summary": "Consultation annulée avant attribution puis relancée.",
                    "confidence": "MEDIUM",
                },
                "cost_audit": {
                    "audit_notes": ["Poste forfaitaire non sourcé."],
                    "suspected_overestimated_lines": [],
                },
                "ranked_hypotheses": [
                    {
                        "rank": 1,
                        "code": "SPEC_EQUIVALENT_LEVERAGE",
                        "title": "Ajustement du besoin avant relance",
                        "likelihood": "MEDIUM",
                        "status": "HYPOTHESE_INDICATIVE",
                        "explanation": "L'acheteur a annulé puis publié des relances successives.",
                        "supporting_signals": ["Décision d'annulation officielle"],
                        "counter_signals": ["Motif détaillé non publié"],
                        "verification_needed": "Comparer le BPDE de la relance 36/2026.",
                    }
                ],
                "non_award_diagnosis": {
                    "summary": "Annulation administrative suivie de relances 33/2026, 34/2026 et 36/2026.",
                },
                "next_bid_actions": [
                    {
                        "priority": 1,
                        "target_area": "COSTING",
                        "action": "Sourcer le tarif unitaire agent x mois sur la relance 36/2026.",
                        "expected_impact": "Fiabiliser le plancher HT avant dépôt.",
                    }
                ],
            },
            "input_tokens": 900,
            "output_tokens": 350,
            "thinking_tokens": 0,
            "cost_usd": 0.0004,
            "latency_ms": 820,
        }

    res = await run_v3_post_mortem_pipeline(
        ctx=ctx,
        config={"v3_stage1_model": "gemini-3.5-flash-lite"},
        stage_caller=_fake_caller,
    )
    report = res["report"]
    assert report["analysis_mode"] == "post_mortem"
    assert report["decision"]["verdict"] == "POST_MORTEM"
    assert report["cost_audit"]["reliability"] == "UNRELIABLE"
    assert report["non_award_diagnosis"] is not None
    sec_ids = {s["section_id"] for s in report["full_report"]["sections"]}
    assert {"cost_audit", "margin_sensitivity", "ranked_hypotheses", "winner_profile", "next_bid_actions", "non_award_diagnosis"} <= sec_ids
    md = render_post_mortem_brief_markdown(report)
    assert "Diagnostic Post-Mortem" in md
    assert "PV de réception" in md

    # Verify prompt & payload helpers standalone
    assert "GARDE-FOU NON-ACCUSATOIRE" in build_post_mortem_system_prompt()
    assert "ZÉRO JARGON" in build_post_mortem_system_prompt()
    assert "416584" in build_post_mortem_user_payload(ctx, compute_post_mortem_economics(ctx))


def test_zero_jargon_sanitizer_strips_internal_codes_and_field_names():
    from src.engine.v3.post_mortem import assemble_post_mortem_report

    ctx = PostMortemContext(
        portal_id=412597,
        reference="24/2026/CAGBMK",
        title="Portail web",
        source_type="bdc",
        outcome_status="attribue",
        winner_name="HIGH SKILLS",
        awarded_amount_ttc=79200.0,
        devis_received_count=15,
        our_total_cost_ht=60000.0,
        estimation_source="auto_specs_heuristic",
    )
    econ = compute_post_mortem_economics(ctx)
    dirty_llm = {
        "headline_verdict": {
            "code": "OUR_COST_INFLATED",
            "label": "Le signal POSSIBLE_OUR_COST_INFLATED détecté",
            "summary": "Compatible avec le preset freelance_local et devis_received_count = 15.",
            "confidence": "HIGH",
        },
        "ranked_hypotheses": [
            {
                "rank": 1,
                "code": "REFERENCE_BUILDING_PLAY",
                "title": "Stratégie prise de référence",
                "likelihood": "MEDIUM",
                "status": "HYPOTHESE_INDICATIVE",
                "explanation": "Winner profile: is_new_entrant = true, total_wins = 1 sur le portail.",
                "supporting_signals": [
                    "Winner profile: is_new_entrant = true, total_wins = 1",
                    "devis_received_count = 15",
                ],
                "counter_signals": ["Marge positive avec cms_reuse"],
                "verification_needed": "Vérifier CPS_WBS_ESTIMATE.",
            }
        ],
        "winner_scenario_inference": {
            "likely_preset_code": "freelance_local",
            "how_they_managed_it": "Modèle freelance_local compatible avec 66 000 DH HT.",
        },
        "next_bid_actions": [
            {"priority": 1, "target_area": "COSTING", "action": "Utiliser pme_internal ou cms_reuse.", "expected_impact": "Gain immédiat."}
        ],
    }
    rep = assemble_post_mortem_report(ctx=ctx, econ=econ, llm_parsed=dirty_llm, model="gemini-3.5-flash-lite")

    user_texts = [
        rep["headline_verdict"]["label"],
        rep["headline_verdict"]["summary"],
        rep["ranked_hypotheses"][0]["explanation"],
        " ".join(rep["ranked_hypotheses"][0]["supporting_signals"]),
        " ".join(rep["ranked_hypotheses"][0]["counter_signals"]),
        rep["ranked_hypotheses"][0]["verification_needed"],
        rep["winner_scenario_inference"]["how_they_managed_it"],
        rep["next_bid_actions"][0]["action"],
    ]
    joined = " | ".join(user_texts)
    for forbidden in (
        "POSSIBLE_OUR_COST_INFLATED",
        "is_new_entrant",
        "total_wins",
        "devis_received_count",
        "freelance_local",
        "cms_reuse",
        "pme_internal",
        "CPS_WBS_ESTIMATE",
    ):
        assert forbidden not in joined, f"Leaked raw code {forbidden!r} in: {joined}"
    assert "15 entreprises ont répondu" in joined
    assert "nouvel acteur" in joined.lower()
