"""Offline deterministic tests for 3D specialist rate cards, wholesale waterfall, scale tiers, and costing prompts."""

from __future__ import annotations

import pytest

from src.engine.agent.price_research import PRICE_RESEARCH_SYSTEM_PROMPT
from src.engine.v3.bpde_line_grounder import (
    BPDE_LINE_ANALYZE_SYSTEM_PROMPT,
    analyze_bpde_line_from_pdfs,
    compute_line_plan_totals,
)
from src.engine.v3.cost_grounding import (
    COST_ARCHETYPE_AND_WBS_SYSTEM_PROMPT,
    compute_grounded_cost_scenarios,
    extract_cost_grounding_plan,
)
from src.engine.v3.rate_cards import (
    classify_tender_scale_tier,
    compute_wholesale_channel_bridge,
    extract_cps_staffing_excerpts,
    resolve_specialist_tjm_ht,
)
from src.profiles.schema import PricingDefaults


def test_cf1_specialist_rate_differentiation_and_subcontract_promotion():
    cyber = resolve_specialist_tjm_ht("cybersecurity_passi", "senior", "INTERNAL_LOADED")
    pmo = resolve_specialist_tjm_ht("pmo_chef_projet", "senior", "INTERNAL_LOADED")
    dev = resolve_specialist_tjm_ht("dev_web_mobile", "senior", "INTERNAL_LOADED")
    tech = resolve_specialist_tjm_ht("technicien_terrain_cctv_elec", "senior", "INTERNAL_LOADED")

    assert cyber["tjm_ht"] > pmo["tjm_ht"] > dev["tjm_ht"] > tech["tjm_ht"]
    assert cyber["unmapped"] is False

    # Missing PASSI/DGSSI certification auto-promotes to PARTNER_SUBCONTRACT + quote required
    cyber_ext = resolve_specialist_tjm_ht(
        "cybersecurity_passi",
        "senior",
        "INTERNAL_LOADED",
        required_certifications=["PASSI DGSSI", "ISO 27001 LA"],
        tenant_certifications=[],
    )
    assert cyber_ext["sourcing_mode"] == "PARTNER_SUBCONTRACT"
    assert cyber_ext["tjm_ht"] == 7000.0
    assert cyber_ext["needs_quote"] is True
    assert any("SUBCONTRACT_QUOTE_REQUIRED" in w for w in cyber_ext["warnings"])

    # Unknown specialist role is NEVER silently coerced without warning
    unk = resolve_specialist_tjm_ht("quantum_unicorn_specialist", "senior", "INTERNAL_LOADED")
    assert unk["unmapped"] is True
    assert unk["needs_quote"] is True
    assert any("UNMAPPED_SPECIALIST_ROLE" in w for w in unk["warnings"])

    # Role absent from tenant_internal_roles auto-promotes to EXTERNAL_FREELANCE
    ext_role = resolve_specialist_tjm_ht(
        "erp_sap_oracle",
        "senior",
        "INTERNAL_LOADED",
        tenant_internal_roles=["dev_web_mobile", "pmo_chef_projet"],
    )
    assert ext_role["sourcing_mode"] == "EXTERNAL_FREELANCE"
    assert ext_role["tjm_ht"] == 5500.0


@pytest.mark.asyncio
async def test_cf2_daily_profile_spec_and_loaded_tjm_in_bpde_line_grounder():
    # J/H line priced deterministically from daily_profile_spec (zero LLM MAD guessing!)
    jh_plan = compute_line_plan_totals(
        {
            "wbs_tasks": [],
            "daily_profile_spec": {
                "role_specialty": "cybersecurity_passi",
                "seniority": "senior",
                "sourcing_mode": "PARTNER_SUBCONTRACT",
                "certifications": ["PASSI"],
            },
            "unit_estimate_ht": {},
        },
        qty=20.0,
    )
    assert jh_plan["pu_ht_base"] == 7000.0
    assert jh_plan["line_total_base_ht"] == 140000.0
    assert jh_plan["daily_profile_resolved"]["sourcing_mode"] == "PARTNER_SUBCONTRACT"

    # analyze_bpde_line_from_pdfs injects scale_tier + allowed_role_specialties and loads 3D TJM
    seen_payloads = []

    async def _fake_caller(**kwargs):
        seen_payloads.append(kwargs["user_payload"])
        return {
            "parsed": {
                "archetype": "EFFORT_WBS",
                "scope_summary": "Audit sécurité + PMO.",
                "wbs_tasks": [
                    {
                        "task": "Audit intrusion PASSI",
                        "phase": "security_compliance",
                        "role_specialty": "cybersecurity_passi",
                        "seniority": "senior",
                        "sourcing_mode": "PARTNER_SUBCONTRACT",
                        "min_jh": 5,
                        "likely_jh": 8,
                        "max_jh": 12,
                    },
                    {
                        "task": "Pilotage PMO",
                        "phase": "governance_pmo",
                        "role_specialty": "pmo_chef_projet",
                        "seniority": "senior",
                        "sourcing_mode": "INTERNAL_LOADED",
                        "min_jh": 4,
                        "likely_jh": 6,
                        "max_jh": 9,
                    },
                ],
                "confidence": "MEDIUM",
            },
            "latency_ms": 10,
            "cost_usd": 0.0,
        }

    res = await analyze_bpde_line_from_pdfs(
        ref="P1",
        designation="Refonte portail sécurisé",
        unit="Forfait",
        qty=1.0,
        excerpts=[{"file": "CPS.pdf", "article": "Art. 12", "snippet": "Audit PASSI + COPIL mensuel + VABF/VSR + réversibilité"}],
        title="Refonte portail national",
        source_type="ao",
        sector="software_data",
        estimation_mad=4_500_000.0,
        stage_caller=_fake_caller,
    )
    assert "AO_ENTERPRISE" in seen_payloads[0]
    assert "cybersecurity_passi" in seen_payloads[0]
    assert res["scale_tier"] == "AO_ENTERPRISE"
    # Cyber subcontract = 8 * 7000 = 56,000; PMO internal loaded = 6 * round((1750/0.78)*1.12, 2) = 6 * 2512.82 = 15,076.92
    assert res["wbs_tasks"][0]["tjm_ht"] == 7000.0
    assert res["wbs_tasks"][1]["tjm_ht"] == 2512.82
    assert res["line_total_base_ht"] == round(56000.0 + 6 * 2512.82, 2)


def test_cf3_scale_tier_staffing_excerpts_and_zero_prompt_anchoring():
    bdc_scale = classify_tender_scale_tier(source_type="bdc", estimation_mad=180_000.0)
    ao_std = classify_tender_scale_tier(source_type="ao", estimation_mad=1_200_000.0)
    ao_ent = classify_tender_scale_tier(
        source_type="ao",
        estimation_mad=5_000_000.0,
        dce_text="Qualification PASSI DGSSI exigée, COPIL mensuel, VABF/VSR et réversibilité.",
    )
    assert bdc_scale["scale_tier"] == "BDC_LEAN"
    assert ao_std["scale_tier"] == "AO_STANDARD"
    assert ao_ent["scale_tier"] == "AO_ENTERPRISE"

    # Zero concrete dummy numbers anchoring the prompts
    assert '"min_jh": 1.0' not in COST_ARCHETYPE_AND_WBS_SYSTEM_PROMPT
    assert '"warranty_months": 12' not in COST_ARCHETYPE_AND_WBS_SYSTEM_PROMPT
    assert '"min_jh": 2' not in BPDE_LINE_ANALYZE_SYSTEM_PROMPT
    assert "daily_profile_spec" in BPDE_LINE_ANALYZE_SYSTEM_PROMPT
    assert "price_tier" in PRICE_RESEARCH_SYSTEM_PROMPT

    # Dedicated staffing excerpt extractor finds Moyens Humains buried in long CPS
    bundle = {
        "files_included": [
            {
                "filename": "CPS.pdf",
                "text": ("Clause administrative standard.\n" * 80)
                + "\nARTICLE 14 : MOYENS HUMAINS ET ÉQUIPE PROJET\nLe soumissionnaire doit fournir les CV et diplômes d'un Chef de Projet PMP (10 ans d'expérience) et d'un Expert Cybersécurité certifié PASSI / ISO 27001.\n",
            }
        ]
    }
    staff_ex = extract_cps_staffing_excerpts(bundle)
    assert len(staff_ex) == 1
    assert "PASSI" in staff_ex[0] and "PMP" in staff_ex[0]


def test_cf4_wholesale_retail_and_import_landed_channel_waterfall():
    # B2C retail on 60 units bridges down -30% to estimated wholesale
    b2c = compute_wholesale_channel_bridge(
        10000.0,
        source_kind="moroccan_retailer",
        price_tier="b2c_retail",
        volume_qty=60,
    )
    assert b2c["unit_base_ht"] == 7000.0
    assert b2c["channel_tag"] == "ESTIMATED_WHOLESALE_FROM_RETAIL"
    assert b2c["needs_quote"] is True

    # Authorized Tier-1 distributor on 60 units applies -15% deal-reg
    dist = compute_wholesale_channel_bridge(
        10000.0,
        source_kind="authorized_distributor",
        price_tier="tier1_distributor",
        volume_qty=60,
    )
    assert dist["unit_base_ht"] == 8500.0
    assert dist["channel_tag"] == "TIER1_DISTRIBUTOR"

    # International fallback applies sector Moroccan landed-import multiplier (IT +14%, furniture +35%)
    imp_it = compute_wholesale_channel_bridge(
        10000.0,
        market_scope="international_fallback",
        sector="it_hardware",
    )
    imp_mob = compute_wholesale_channel_bridge(
        10000.0,
        market_scope="international_fallback",
        sector="bureau_mobilier",
    )
    assert imp_it["unit_base_ht"] == 11400.0
    assert imp_mob["unit_base_ht"] == 13500.0
    assert imp_it["channel_tag"] == "IMPORT_LANDED_ESTIMATE"

    # End-to-end compute_grounded_cost_scenarios honors price_tier='b2c_retail' and 3D role_specialty
    gc = compute_grounded_cost_scenarios(
        line_items=[
            {"item_order": 1, "designation": "PC Pro Core i7", "quantity": 60, "unit": "U"},
            {"item_order": 2, "designation": "Audit sécurité PASSI", "quantity": 1, "unit": "F"},
        ],
        plan={
            "lines": [
                {"item_order": 1, "archetype": "SKU_HARDWARE"},
                {
                    "item_order": 2,
                    "archetype": "EFFORT_WBS",
                    "wbs_tasks": [
                        {
                            "task": "Pentest & Audit PASSI",
                            "phase": "security_compliance",
                            "role_specialty": "cybersecurity_passi",
                            "seniority": "senior",
                            "sourcing_mode": "PARTNER_SUBCONTRACT",
                            "min_jh": 5,
                            "likely_jh": 10,
                            "max_jh": 15,
                        }
                    ],
                },
            ]
        },
        evidence_rows=[
            {
                "line_order": 1,
                "supplier_name": "UltraPC.ma",
                "verification_status": "GROUNDED_WEB",
                "match_type": "exact",
                "price_ht_normalized": 10000.0,
                "source_kind": "moroccan_retailer",
                "price_tier": "b2c_retail",
                "market_scope": "morocco",
            }
        ],
        source_type="ao",
        title="Fourniture 60 PC et audit PASSI",
    )
    assert gc.lines[0].base_cost_ht == 420000.0  # 60 * 7000 DH wholesale bridged from 10k B2C retail
    assert gc.lines[1].base_cost_ht == 70000.0   # 10 JH * 7000 DH PASSI partner rate
    assert gc.lines[1].wbs_tasks[0].role_specialty == "cybersecurity_passi"


@pytest.mark.asyncio
async def test_cf5_extract_cost_grounding_plan_passes_scale_and_roles():
    captured = []

    async def _fake(**kwargs):
        captured.append(kwargs["user_payload"])
        return {"parsed": {"lines": []}, "input_tokens": 10, "output_tokens": 10, "cost_usd": 0.0, "latency_ms": 1}

    await extract_cost_grounding_plan(
        title="Audit Cybersécurité & PMO",
        source_type="ao",
        line_items=[{"item_order": 1, "designation": "Audit PASSI", "quantity": 1, "unit": "F"}],
        dce_excerpts=["Qualification PASSI DGSSI, COPIL mensuel, VABF/VSR."],
        config={"ao_estimation_mad": 4_000_000.0, "sector": "software_data", "internal_roles": ["dev_web_mobile"]},
        stage_caller=_fake,
    )
    assert "AO_ENTERPRISE" in captured[0]
    assert "cybersecurity_passi" in captured[0]
    assert "dev_web_mobile" in captured[0]

    pd = PricingDefaults(
        tjm_utilization_rate=0.75,
        internal_roles=["dev_web_mobile", "pmo_chef_projet"],
        certifications=["ISO 27001"],
        role_rate_card_ht={"dev_web_mobile": {"senior": 2100.0}},
    )
    assert pd.tjm_utilization_rate == 0.75
    assert pd.role_rate_card_ht["dev_web_mobile"]["senior"] == 2100.0
