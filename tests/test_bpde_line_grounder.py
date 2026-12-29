"""Offline unit tests for per-BPDE PDF evidence extraction and grounded cost breakdown."""

from __future__ import annotations

import pytest

from src.engine.v3.bpde_line_grounder import (
    analyze_bpde_line_from_pdfs,
    compute_line_plan_totals,
    extract_bpde_line_pdf_evidence,
)


def _sample_dce_bundle():
    return {
        "files_included": [
            {
                "filename": "CPS_Refonte_Portails_V3.pdf",
                "text": (
                    "ARTICLE 28 : PROFIL DES INTERVENANTS\n"
                    "Le Titulaire doit mobiliser un Chef de projet senior et des développeurs confirmés.\n"
                    "ARTICLE 30 : CONTEXTE ET OBJECTIFS DU MARCHE — Portail Internet\n"
                    "Refonte complète du portail internet institutionnel avec accessibilité, multilingue FR/AR et SEO.\n"
                    "ARTICLE 31 : DESCRIPTION DES PRESTATIONS ET EXIGENCES TECHNIQUES\n"
                    "Portail intranet collaboratif, SSO LDAP, gestion documentaire et formation des administrateurs.\n"
                    "Garantie de 12 mois à compter de la réception provisoire. Délai d'exécution : 90 jours.\n"
                ),
            },
            {
                "filename": "RC_Refonte_Portails_V3.pdf",
                "text": (
                    "ARTICLE 10 : CRITERES D'EVALUATION\n"
                    "Evaluation des profils clés : expérience UX/UI, portail internet et sécurité applicative.\n"
                ),
            },
        ]
    }


def test_extract_bpde_line_pdf_evidence_matches_exact_line_and_articles():
    ev = extract_bpde_line_pdf_evidence(
        _sample_dce_bundle(),
        ref="BPDE-P1",
        designation="Assistance technique à la mise en place du nouveau portail internet",
        unit="Ensemble",
        qty=1.0,
    )
    assert ev["ref"] == "BPDE-P1"
    assert len(ev["excerpts"]) >= 1
    joined = "\n".join(e["snippet"] for e in ev["excerpts"]).lower()
    assert "portail internet" in joined
    assert ev["contract_signals"]["warranty_months"] == 12
    assert ev["contract_signals"]["mentions_training"] is True
    assert ev["contract_signals"]["mentions_profiles"] is True


def test_compute_line_plan_totals_wbs_and_unit_rates():
    wbs_plan = {
        "archetype": "EFFORT_WBS",
        "wbs_tasks": [
            {"task": "Cadrage & UX", "profile": "senior", "min_jh": 5, "likely_jh": 10, "max_jh": 15, "pdf_basis": "CPS Art. 30"},
            {"task": "Développement portail", "profile": "confirmed", "min_jh": 20, "likely_jh": 30, "max_jh": 45, "pdf_basis": "CPS Art. 30"},
            {"task": "Formation", "profile": "junior", "min_jh": 2, "likely_jh": 4, "max_jh": 6, "pdf_basis": "CPS Art. 31"},
        ],
    }
    res = compute_line_plan_totals(
        wbs_plan,
        qty=1.0,
        tjm_grid={"junior": 600, "confirmed": 1000, "senior": 1500, "lead": 2000},
    )
    # 10*1500 + 30*1000 + 4*600 = 15000 + 30000 + 2400 = 47,400 DH HT
    assert res["total_jh_base"] == 44.0
    assert res["line_total_base_ht"] == 47400.0
    assert res["pu_ht_base"] == 47400.0
    assert res["line_total_min_ht"] < res["line_total_base_ht"] < res["line_total_max_ht"]

    # Unit J/H line (qty=100) keeps PU per 1 day!
    unit_plan = {
        "archetype": "EFFORT_WBS",
        "wbs_tasks": [],
        "unit_estimate_ht": {"min": 1000, "base": 1500, "max": 2200, "rationale": "Profil senior CPS"},
    }
    res_u = compute_line_plan_totals(unit_plan, qty=100.0)
    assert res_u["pu_ht_base"] == 1500.0
    assert res_u["line_total_base_ht"] == 150000.0


@pytest.mark.asyncio
async def test_analyze_bpde_line_from_pdfs_mocked_and_empty_excerpts_low_conf():
    async def fake_caller(**kwargs):
        assert "ARTICLE 30" in kwargs["user_payload"]
        return {
            "model": "gemini-3.5-flash-lite",
            "cost_usd": 0.0004,
            "latency_ms": 420,
            "parsed": {
                "archetype": "EFFORT_WBS",
                "scope_summary": "Refonte du portail internet FR/AR avec accessibilité et SEO.",
                "requirements": [
                    {"source_file": "CPS_Refonte_Portails_V3.pdf", "article": "ARTICLE 30", "requirement": "Portail multilingue FR/AR"},
                ],
                "wbs_tasks": [
                    {"task": "UX & Architecture", "profile": "senior", "min_jh": 5, "likely_jh": 8, "max_jh": 12, "pdf_basis": "CPS Art. 30"},
                    {"task": "Dev portail", "profile": "confirmed", "min_jh": 15, "likely_jh": 25, "max_jh": 40, "pdf_basis": "CPS Art. 30"},
                ],
                "hidden_cost_flags": ["Garantie 12 mois"],
                "missing_from_pdf": ["Nombre exact de gabarits de pages"],
                "confidence": "HIGH",
            },
        }

    ev = extract_bpde_line_pdf_evidence(
        _sample_dce_bundle(),
        ref="BPDE-P1",
        designation="Portail internet",
    )
    out = await analyze_bpde_line_from_pdfs(
        ref="BPDE-P1",
        designation="Portail internet",
        unit="Ensemble",
        qty=1.0,
        excerpts=ev["excerpts"],
        title="Refonte des portails",
        stage_caller=fake_caller,
    )
    assert out["confidence"] == "HIGH"
    assert out["line_total_base_ht"] == 8 * 1500 + 25 * 1000
    assert out["requirements"][0]["article"] == "ARTICLE 30"
    assert out["missing_from_pdf"] == ["Nombre exact de gabarits de pages"]

    # Empty excerpts ALWAYS forces confidence=LOW regardless of LLM claim
    out_empty = await analyze_bpde_line_from_pdfs(
        ref="BPDE-P9",
        designation="Ligne sans PDF",
        unit="Ensemble",
        qty=1.0,
        excerpts=[],
        stage_caller=lambda **kw: _fake_high(),
    )
    assert out_empty["confidence"] == "LOW"


async def _fake_high():
    return {"model": "test", "cost_usd": 0.0, "latency_ms": 1, "parsed": {"confidence": "HIGH", "wbs_tasks": []}}


@pytest.mark.asyncio
async def test_analyze_all_bpde_lines_parallel_cache_and_gc_preservation():
    from src.engine.v3.bpde_line_grounder import (
        analyze_all_bpde_lines_from_pdfs,
        attach_bpde_line_plans_to_grounded_cost,
    )
    from src.engine.v3.pricing_limits import sync_grounded_cost_from_bpde

    calls = []

    async def fake_caller(**kwargs):
        calls.append(kwargs["user_payload"])
        return {
            "model": "gemini-3.5-flash-lite",
            "cost_usd": 0.0005,
            "latency_ms": 200,
            "parsed": {
                "archetype": "EFFORT_WBS",
                "scope_summary": "Résumé tiré du CPS.",
                "requirements": [{"source_file": "CPS.pdf", "article": "Art. 31", "requirement": "SSO LDAP"}],
                "wbs_tasks": [{"task": "Dev", "profile": "confirmed", "min_jh": 5, "likely_jh": 10, "max_jh": 15, "pdf_basis": "CPS Art. 31"}],
                "hidden_cost_flags": ["Garantie 12 mois"],
                "missing_from_pdf": ["Nombre exact de modules"],
                "confidence": "MEDIUM",
            },
        }

    bpde_lines = [
        {"ref": "BPDE-P1", "designation": "Portail internet", "unit": "Ensemble", "qty": 1.0},
        {"ref": "BPDE-P2", "designation": "Portail intranet", "unit": "Ensemble", "qty": 1.0},
    ]
    # Pre-cache BPDE-P1 so ONLY BPDE-P2 calls the LLM!
    plans, meta = await analyze_all_bpde_lines_from_pdfs(
        dce_bundle=_sample_dce_bundle(),
        bpde_lines=bpde_lines,
        existing_plans={"BPDE-P1": {"ref": "BPDE-P1", "scope_summary": "Cached P1", "wbs_tasks": [{"task": "T1", "profile": "senior", "min_jh": 2, "likely_jh": 4, "max_jh": 6}]}},
        title="Refonte Portails",
        stage_caller=fake_caller,
    )
    assert meta["cached"] == 1
    assert meta["analyzed"] == 1
    assert len(calls) == 1
    assert "intranet" in calls[0].lower()

    # Attach to grounded_cost & confirm sync_grounded_cost_from_bpde preserves WBS + PDF requirements!
    gc = {
        "lines": [
            {"item_order": 1, "ref": "BPDE-P1", "designation": "Portail internet", "quantity": 1.0, "base_cost_ht": 100000.0, "wbs_tasks": []},
            {"item_order": 2, "ref": "BPDE-P2", "designation": "Portail intranet", "quantity": 1.0, "base_cost_ht": 80000.0, "wbs_tasks": []},
        ]
    }
    enriched = attach_bpde_line_plans_to_grounded_cost(gc, plans)
    assert enriched["lines"][0]["pdf_scope_summary"] == "Cached P1"
    assert len(enriched["lines"][1]["wbs_tasks"]) == 1
    assert enriched["lines"][1]["pdf_requirements"][0]["requirement"] == "SSO LDAP"

    synced = sync_grounded_cost_from_bpde(
        enriched,
        {
            "tva_rate": 20.0,
            "bpde_lines": [
                {"ref": "BPDE-P1", "designation": "Portail internet", "qty": 1.0, "unit": "Ensemble", "pu_ht": 150000.0, "pu_source": "manual_quote"},
                {"ref": "BPDE-P2", "designation": "Portail intranet", "qty": 1.0, "unit": "Ensemble", "pu_ht": 120000.0, "pu_source": "ai_estimate"},
            ],
            "bpde_cost_rollup": {"complete": True, "purchase_total_ht": 270000.0, "financing_overhead_ht": 0.0, "all_user_quoted": False},
        },
    )
    assert synced["lines"][0]["pdf_scope_summary"] == "Cached P1"
    assert len(synced["lines"][1]["wbs_tasks"]) == 1
    assert synced["lines"][1]["pdf_missing_from_pdf"] == ["Nombre exact de modules"]
    assert synced["lines"][0]["archetype"] == "VERIFIED_BPDE_QUOTE"
    assert synced["lines"][1]["archetype"] == "EFFORT_WBS"


def test_service_archetype_classification_and_zero_drift_parametric_tma():
    from src.engine.v3.bpde_line_grounder import (
        classify_service_billing_archetype,
        compute_loaded_moroccan_tjm_grid,
        compute_parametric_bpde_line_plan,
    )

    assert classify_service_billing_archetype(
        "Maintenance évolutive et corrective du système d'information",
        unit="Forfait",
        qty=1.0,
    ) == "tma_corrective_evolutive"
    assert classify_service_billing_archetype("Assistance technique", unit="Jours*Hommes", qty=60) == "regie_fte"
    assert classify_service_billing_archetype("Audit de sécurité SI", unit="Forfait", qty=1) == "audit_study"
    assert classify_service_billing_archetype("Refonte du portail web", unit="Ensemble", qty=1) == "forfait_project"

    # Loaded TJM accounts for utilization & overhead (1000 / 0.78 * 1.12 ≈ 1435.9)
    loaded = compute_loaded_moroccan_tjm_grid(
        {"junior": 600, "confirmed": 1000, "senior": 1500, "lead": 2000},
        utilization_rate=0.78,
        overhead_pct=0.12,
    )
    assert loaded["confirmed"] > 1400.0
    assert loaded["senior"] > 2100.0

    # Zero-drift determinism: calling twice with identical drivers yields identical output
    kwargs = dict(
        ref="P1",
        designation="Volets évolutif et correctif du SI",
        unit="Forfait",
        qty=1.0,
        service_archetype="tma_corrective_evolutive",
        drivers={
            "duration_months": 12,
            "complexity": "M",
            "sla_tier": "4h",
            "tickets_per_month": 10,
            "evolutive_jh": 50,
            "include_transition": True,
            "include_reversibility": True,
            "utilization_rate": 0.78,
            "overhead_pct": 0.12,
            "risk_buffer_pct": 0.15,
        },
        contract_signals={"duration_months": 12, "has_reversibility": True},
    )
    run1 = compute_parametric_bpde_line_plan(**kwargs)
    run2 = compute_parametric_bpde_line_plan(**kwargs)
    assert run1["wbs_tasks"] == run2["wbs_tasks"]
    assert run1["line_total_base_ht"] == run2["line_total_base_ht"]
    assert run1["p80_total_ht"] == run2["p80_total_ht"]
    assert run1["estimation_mode"] == "PARAMETRIC_ZERO_LLM"
    assert run1["line_total_min_ht"] < run1["pert_total_ht"] < run1["p80_total_ht"] < run1["line_total_max_ht"]
    assert run1["recommended_bid_ht"] > run1["p80_total_ht"]
    task_names = " | ".join(t["task"] for t in run1["wbs_tasks"])
    assert "Transition-in" in task_names
    assert "Maintenance corrective" in task_names
    assert "Volet évolutif" in task_names
    assert "Pilotage" in task_names
    assert "Réversibilité" in task_names


@pytest.mark.asyncio
async def test_analyze_bpde_line_caps_confidence_when_multiple_items_missing():
    async def fake_caller(**kwargs):
        return {
            "model": "gemini-3.5-flash-lite",
            "cost_usd": 0.0003,
            "latency_ms": 120,
            "parsed": {
                "archetype": "EFFORT_WBS",
                "scope_summary": "TMA évolutive et corrective",
                "requirements": [],
                "wbs_tasks": [
                    {"task": "Dev", "profile": "confirmed", "min_jh": 20, "likely_jh": 50, "max_jh": 90},
                ],
                "missing_from_pdf": [
                    "Volume de tickets mensuel absent",
                    "Nombre d'applications et stack technique absents",
                ],
                "confidence": "HIGH",
            },
        }

    ev = extract_bpde_line_pdf_evidence(
        _sample_dce_bundle(),
        ref="BPDE-TMA",
        designation="Portail internet maintenance évolutive et corrective",
    )
    out = await analyze_bpde_line_from_pdfs(
        ref="BPDE-TMA",
        designation="Portail internet maintenance évolutive et corrective",
        unit="Forfait",
        qty=1.0,
        excerpts=ev["excerpts"],
        stage_caller=fake_caller,
    )
    assert out["confidence"] == "LOW"
    assert out["confidence_capped_reason"] is not None
    assert out["service_archetype"] == "tma_corrective_evolutive"
    codes = {c["code"] for c in out["sanity_checks"]}
    assert "wide_spread" in codes
    assert "low_confidence_gate" in codes
    assert "light_senior_mix" in codes


