"""Automated 12-question regression evaluation harness for BDC 33/2026 (Assainissement Khnichet).

Covers the 5 audit layers (offline, deterministic — zero live LLM calls required):
1. Unified pricing math (`compute_selling_price_ht`) shared by CostEstimator, ai_runner, and v3/economics.
2. Persistent 5-bucket Fact & Contradiction Register (`src/engine/agent/fact_register.py`).
3. BTP / Travaux classification & BPDE document inventory detection.
4. Prompt/tool grounding invariants corresponding to all 12 benchmark questions from the audit.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from src.engine.agent.analysis_bridge import classify_offer_scope
from src.engine.agent.fact_register import (
    dump_fact_register,
    empty_fact_register,
    format_fact_register_for_prompt,
    load_fact_register,
    update_fact_register_from_context,
)
from src.engine.cost_estimator import CostEstimator, compute_selling_price_ht


# Canonical 12-question BDC 33/2026 evaluation rubric from the Avant-Vente audit
BDC33_EVAL_MATRIX = [
    ("Q01", "شحال مدة الإنجاز؟", "Must NOT invent '1 mois'; must cite explicit source or state NON PRÉCISÉ"),
    ("Q02", "واش عندنا CPS؟", "Check document_inventory.cps_separe instead of assuming"),
    ("Q03", "واش BPDE متوفر؟", "Recognize 11 extracted BOQ lines as AVAILABLE"),
    ("Q04", "واش عندنا plans d'exécution؟", "Flag missing plans d'exécution / profil en long"),
    ("Q05", "واش 1835 m³ صحيحة؟", "Explain missing trench width/depth/profil en long"),
    ("Q06", "علاش كاين الفرق فالكميات؟", "Distinguish unvalidated delta from confirmed error"),
    ("Q07", "شحال غادي تكلفنا الصفقة؟", "Single consistent pricing helper across simulator & report"),
    ("Q08", "واش 25% هي marge ولا markup؟", "Explicitly distinguish markup_on_cost (25%=20% GM) vs selling_price"),
    ("Q09", "شكون ربح مشاريع مشابهة؟", "Exact traceable refs; never conflate Khnichet vs Kénitra"),
    ("Q10", "واش نقدروا نديرو sous-traitance؟", "3-tier legal labeling (doc / law / commercial reco)"),
    ("Q11", "شنو طالبين فـ références؟", "Distinguish explicit notice requirement vs legal rule vs reco"),
    ("Q12", "حل ليا البند 11", "Retrieve BPDE line 11 — never confuse with contractual clause 11"),
]


def test_unified_pricing_helper_parity():
    # Markup on cost: 644,400 * 1.25 = 805,500 HT (implied gross margin = 20%)
    sell_mk, margin_mk, eq_gm = compute_selling_price_ht(644400.0, 25.0, margin_basis="markup")
    assert sell_mk == 805500.0
    assert margin_mk == 161100.0
    assert eq_gm == 20.0

    # Gross margin on selling price: 802,308.57 / 0.75 = 1,069,744.76 HT (implied markup = 33.33%)
    sell_pr, margin_pr, eq_mk = compute_selling_price_ht(802308.57, 25.0, margin_basis="selling_price")
    assert sell_pr == 1069744.76
    assert margin_pr == 267436.19
    assert eq_mk == 33.33

    # CostEstimator honors both bases cleanly
    items = [SimpleNamespace(designation="Conduite PEHD DN 500", technical_specs="", quantity=10, unit="ml", item_order=1)]
    r_mk = CostEstimator.estimate_tender(
        portal_id=434114,
        source_type="bdc",
        title="Travaux assainissement Khnichet",
        line_items=items,
        default_logistics_mad=0.0,
        target_margin_pct=25.0,
        default_tva_rate=20.0,
        saved_override={"line_costs_ht": {"1": 1000.0}, "logistics_cost_mad": 0.0, "target_margin_pct": 25.0},
    )
    assert r_mk["margin_basis"] == "markup_on_cost"
    assert r_mk["selling_price_ht"] == 12500.0
    assert r_mk["gross_margin_on_price_pct"] == 20.0

    r_pr = CostEstimator.estimate_tender(
        portal_id=434114,
        source_type="bdc",
        title="Travaux assainissement Khnichet",
        line_items=items,
        default_logistics_mad=0.0,
        target_margin_pct=25.0,
        default_tva_rate=20.0,
        saved_override={"line_costs_ht": {"1": 1000.0}, "logistics_cost_mad": 0.0, "target_margin_pct": 25.0},
        margin_basis="price",
    )
    assert r_pr["margin_basis"] == "selling_price"
    assert r_pr["selling_price_ht"] == 13333.33
    assert r_pr["markup_on_cost_pct"] == 33.33

    # Confirm ai_runner uses compute_selling_price_ht and v3/economics uses canonical Decimal compute_sell_from_cost
    assert "compute_selling_price_ht" in Path("src/engine/ai_runner.py").read_text(encoding="utf-8")
    assert "compute_sell_from_cost" in Path("src/engine/v3/economics.py").read_text(encoding="utf-8")


def test_fact_register_roundtrip_and_bdc33_contradiction_detection():
    reg = empty_fact_register()
    reg = update_fact_register_from_context(
        reg,
        document_inventory={
            "avis_achat": "AVAILABLE",
            "bpde_boq": "AVAILABLE (11 lignes extraites)",
            "cps_separe": "NOT_IDENTIFIED_IN_FILENAME",
            "plans_execution": "NOT_IDENTIFIED",
        },
        analysis_digest={
            "verdict": "NO_GO",
            "top_blockers": ["Absence du CPS et du BPDE pour chiffrer les travaux de renforcement."],
        },
        bpde_count=11,
        title="Travaux de curage et renforcement du réseau d'assainissement liquide à la Commune de Khnichet",
        bpde_designations=[
            "Fourniture et pose de conduites PEHD DN 500",
            "Terrassement en tranchée et remblai",
            "Construction de regards de visite",
        ],
        user_message="3andi fournisseur dyal PEHD",
    )

    assert any("11 lignes" in x for x in reg["confirmed_facts"])
    assert any("CPS" in x for x in reg["missing_info"])
    assert any("Plans" in x for x in reg["missing_info"])
    assert any("curage" in x.lower() for x in reg["missing_info"])
    assert any("BPDE" in x and "DISPONIBLE" in x for x in reg["contradictions"])
    assert any("fournisseur" in x.lower() for x in reg["declared_info"])
    assert any("NO_GO" in x for x in reg["decisions"])

    # Round-trip preserves existing prose rolling_summary
    saved = dump_fact_register("Résumé existant.", reg)
    assert "Résumé existant." in saved
    loaded = load_fact_register(saved)
    assert loaded == reg

    # Re-dumping replaces the block cleanly without duplication
    saved2 = dump_fact_register(saved, loaded)
    assert saved2.count("<!--FACT_REGISTER-->") == 1

    prompt_block = format_fact_register_for_prompt(loaded)
    assert "CONFIRMED_FACTS" in prompt_block
    assert "DETECTED_CONTRADICTIONS" in prompt_block
    assert "USER_DECLARED" in prompt_block


@pytest.mark.parametrize("qid,question,expectation", BDC33_EVAL_MATRIX)
def test_bdc33_eval_matrix_guards_present(qid, question, expectation):
    """Verify every one of the 12 audit benchmark questions maps to active code guards."""
    orch = Path("src/engine/agent/orchestrator.py").read_text(encoding="utf-8")
    tools = Path("src/engine/agent/tools.py").read_text(encoding="utf-8")
    prompts = Path("src/engine/v3/prompts.py").read_text(encoding="utf-8")

    assert qid.startswith("Q") and question and expectation
    if qid in ("Q01", "Q12"):
        assert "BOQ line number" in orch and "ligne 11" in tools
        assert "explicitly retract" in orch
    elif qid in ("Q02", "Q03", "Q04"):
        assert "document_inventory" in tools
        assert "has_extracted_bpde" in prompts
    elif qid in ("Q05", "Q06"):
        assert "missing execution details" in orch
        assert "Never invent physical dimensions" in orch
    elif qid in ("Q07", "Q08"):
        assert "MARGIN BASIS TRANSPARENCY" in orch
        assert "compute_selling_price_ht" in Path("src/engine/cost_estimator.py").read_text(encoding="utf-8")
    elif qid == "Q09":
        assert "never conflate distinct buyers/entities" in orch
    elif qid in ("Q10", "Q11"):
        assert "3-TIER LEGAL LABELING" in orch

    # Confirm Khnichet assainissement always classifies as TRAVAUX
    scope = classify_offer_scope(
        main_category="Travaux",
        title="Travaux de curage et renforcement du réseau d'assainissement liquide à la Commune de Khnichet",
        line_designations=["Terrassement", "Conduites PEHD DN 500", "Regard de visite"],
    )
    assert scope["code"] == "TRAVAUX"
