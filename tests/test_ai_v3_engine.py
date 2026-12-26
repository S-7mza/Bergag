"""Offline unit & contract tests for Bergag Analysis Engine v3.0 (Stages 0→4 + API contracts)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import pytest

from src.api.routes.ai_auto import (
    _resolve_engine_version,
    _verdict_for_brief,
    router as ai_auto_router,
)
from src.engine.ai_runner import _filter_comparables_band
from src.engine.v3.documentation import build_default_documentation_register
from src.engine.v3.economics import compute_v3_economics_and_decision
from src.engine.v3.legal_morocco import evaluate_moroccan_legal_compliance
from src.engine.v3.pipeline import build_v3_from_stage_outputs, run_v3_analysis_pipeline
from src.engine.v3.schema import BergagReportV3
from src.models.ai_auto import DEFAULT_AI_RUNTIME_CONFIG, OfferEvidenceDocument


def _make_bdc_433018_fixture():
    """BDC 52/2026 (#433018, OFPPT Oujda, consommables médicaux stériles)."""
    deadline = datetime.now(timezone.utc) + timedelta(hours=60)
    line_items = [
        SimpleNamespace(designation="Seringue stérile 5ml boîte de 100", quantity=2, unit="BOITE", technical_specs=None),
        SimpleNamespace(designation="Masque chirurgical boîte de 50", quantity=3, unit="BOITE", technical_specs=None),
        SimpleNamespace(designation="Champ stérile kit 7 composants", quantity=5, unit="KIT", technical_specs=None),
        SimpleNamespace(designation="Tube EDTA prélèvement sous vide", quantity=4, unit="BOITE", technical_specs=None),
        SimpleNamespace(designation="Test Bowie-Dick autoclavable", quantity=2, unit="PAQUET", technical_specs=None),
    ]
    tender = SimpleNamespace(
        portal_id=433018,
        reference="BDC 52/2026",
        title="Achat de consommables médicaux stériles pour OFPPT Oujda",
        source_type="bdc",
        deadline_at=deadline,
        execution_location="Institut de Formation dans les Métiers de la Santé, Oujda",
        line_items=line_items,
    )
    dce_bundle = {
        "files_included": [
            {
                "filename": "CamScanner 18-12-2026.pdf",
                "role": "avis",
                "text": (
                    "Oujda, le 18 DEC, 2076. Date limite 22 DEC. 2076 à 12h00. "
                    "Dépôt par voie électronique via marchespublics.gov.ma. "
                    "Délai de livraison : 7 jours. Paiement : 120 jours."
                ),
            }
        ],
        "files_skipped": [],
    }
    similarity_data = {
        "similar_awards": [
            {"winner_name": "VALORIT", "amount_ttc": 9506},
            {"winner_name": "STERIFIL", "amount_ttc": 14029},
            {"winner_name": "ROCHE", "amount_ttc": 5939},
            {"winner_name": "BIG HOSPITAL OUTLIER", "amount_ttc": 440255},
        ]
    }
    return tender, dce_bundle, similarity_data


def _sample_stage1_stage2(profile_match: str = "non"):
    stage1 = {
        "gate_inputs": {
            "profile_match": profile_match,
            "regulatory_risk": "eleve",
            "timeline_feasible": False,
        },
        "blockers": [
            {
                "type": "regulatory",
                "severity": "majeur",
                "detail": "Dispositifs médicaux stériles : vérifier autorisation AMMPS / Loi 84-12.",
                "source": "Avis",
            }
        ],
        "conflicts": ["Date OCR 22 DEC 2076 vs date portail 2026"],
        "coverage": {
            "files_read": ["CamScanner 18-12-2026.pdf"],
            "gaps": ["CPS absent", "RC absent", "BPDE signé absent"],
        },
        "lines": [
            {"n": 1, "pack_unit": "BOITE", "units_per_pack": 100, "ambiguities": [], "assumed": None, "docs_required": []},
            {"n": 2, "pack_unit": "BOITE", "units_per_pack": 50, "ambiguities": ["Type EN 14683 non précisé"], "assumed": "Type II", "docs_required": []},
            {"n": 3, "pack_unit": "KIT", "units_per_pack": 7, "ambiguities": [], "assumed": None, "docs_required": []},
            {"n": 4, "pack_unit": "BOITE", "units_per_pack": 100, "ambiguities": ["K2 vs K3"], "assumed": "K2", "docs_required": []},
            {"n": 5, "pack_unit": "PAQUET", "units_per_pack": 1, "ambiguities": [], "assumed": None, "docs_required": []},
        ],
        "conditional_docs": [],
        "checklist": ["Confirmer exigences réglementaires auprès de l'acheteur"],
    }
    stage2 = {
        "lines": [
            {"n": 1, "pu_ht_min": 60, "pu_ht_likely": 85, "pu_ht_max": 120, "source": "marche", "confidence": "moyenne", "basis": "Boîte de 100 seringues stériles", "needs_quote": True},
            {"n": 2, "pu_ht_min": 25, "pu_ht_likely": 40, "pu_ht_max": 70, "source": "marche", "confidence": "moyenne", "basis": "Boîte de 50 masques", "needs_quote": True},
            {"n": 3, "pu_ht_min": 180, "pu_ht_likely": 250, "pu_ht_max": 350, "source": "marche", "confidence": "faible", "basis": "Kit stérile 7 composants", "needs_quote": True},
            {"n": 4, "pu_ht_min": 90, "pu_ht_likely": 130, "pu_ht_max": 190, "source": "marche", "confidence": "moyenne", "basis": "Boîte de 100 tubes EDTA", "needs_quote": True},
            {"n": 5, "pu_ht_min": 110, "pu_ht_likely": 160, "pu_ht_max": 230, "source": "marche", "confidence": "faible", "basis": "Test Bowie-Dick", "needs_quote": True},
        ]
    }
    return stage1, stage2


def test_bdc_433018_medical_regulatory_check_and_outlier_filter():
    tender, dce_bundle, similarity_data = _make_bdc_433018_fixture()
    s1, s2 = _sample_stage1_stage2(profile_match="non")

    # Comparables filter drops 440k outlier and preserves 5.9k-14k band
    kept, discarded, band = _filter_comparables_band(similarity_data["similar_awards"])
    assert discarded == 1
    assert len(kept) == 3
    assert band is not None
    assert band[0] >= 5900 and band[1] <= 14100

    # Full deterministic v3 assembly validates against Pydantic schema
    built = build_v3_from_stage_outputs(
        tender=tender,
        source_type="bdc",
        buyer_name="OFPPT Oujda",
        dce_bundle=dce_bundle,
        similarity_data=similarity_data,
        profile_name="Solutions Numériques & IA",
        stage1_parsed=s1,
        stage2_parsed=s2,
        config=DEFAULT_AI_RUNTIME_CONFIG,
        model_info={"stage1": "mock-s1", "stage2": "mock-s2"},
        payment_days=120,
        delivery_days=7,
        avg_bidders=9.3,
    )
    report = built["report"]
    parsed_model = BergagReportV3.model_validate(report)
    assert parsed_model.meta["schema_version"] == "3.0"

    # Medical devices trigger Law 84-12 / AMMPS as a verification check (not a blind legal blocker)
    comp = report["procurement_compliance"]
    assert comp["submission_route"] == "ELECTRONIC"
    assert comp["electronic_confirmation_required"] is True
    assert any("Loi 84-12" in (r.get("framework") or "") or "84-12" in str(r) for r in comp.get("sector_regulatory_checks", [])) or any(
        "84-12" in str(d) for d in report["documentation"]["conditional_eligibility_documents"]
    )
    # Profile mismatch triggers NO_GO
    assert report["decision"]["verdict"] == "NO_GO"
    # OCR conflict & missing docs preserved
    assert any("2076" in str(c) for c in s1["conflicts"])
    assert len(report["full_report"]["sections"]) == 15
    assert "```json" in built["brief_markdown"]


def test_electronic_vs_physical_bdc_checklist():
    elec = evaluate_moroccan_legal_compliance(
        source_type="bdc",
        title="Fournitures bureau",
        line_texts=["Ramettes papier A4"],
        dce_text="Dépôt par voie électronique sur marchespublics.gov.ma",
    )
    assert elec["submission_route"] == "ELECTRONIC"
    doc_elec = build_default_documentation_register(source_type="bdc", procurement_compliance=elec)
    elec_ids = {d["document_id"] for d in doc_elec["submission_documents"] + doc_elec["after_award_documents"]}
    assert "DOC-SUB-ESIG" in elec_ids
    assert "DOC-AWD-CONF24" in elec_ids

    phys = evaluate_moroccan_legal_compliance(
        source_type="bdc",
        title="Fournitures bureau",
        line_texts=["Ramettes papier A4"],
        dce_text="Dépôt physique sous pli fermé au bureau d'ordre",
    )
    assert phys["submission_route"] == "PHYSICAL"
    doc_phys = build_default_documentation_register(source_type="bdc", procurement_compliance=phys)
    phys_ids = {d["document_id"] for d in doc_phys["submission_documents"] + doc_phys["after_award_documents"]}
    assert "DOC-SUB-ESIG" not in phys_ids
    assert "DOC-AWD-CONF24" not in phys_ids


def test_evidence_reassessment_never_treats_missing_as_ready():
    legal = evaluate_moroccan_legal_compliance(
        source_type="bdc",
        title="Achat matériel informatique",
        line_texts=["PC portables"],
        dce_text="Dépôt physique sous pli fermé",
    )
    doc_missing = build_default_documentation_register(source_type="bdc", procurement_compliance=legal)
    assert doc_missing["submission_readiness"] == "NOT_VERIFIED"
    assert doc_missing["overall_readiness"] == "NOT_VERIFIED"

    # Flipping mandatory submission doc to PROVIDED_AND_VALID updates readiness deterministically
    doc_ready = build_default_documentation_register(
        source_type="bdc",
        procurement_compliance=legal,
        evidence_overrides={"DOC-SUB-DEVIS": {"evidence_status": "PROVIDED_AND_VALID"}},
    )
    assert doc_ready["submission_readiness"] == "READY"
    assert doc_ready["overall_readiness"] == "READY"


def test_economics_margin_vs_markup_and_ev_math():
    tender, dce_bundle, similarity_data = _make_bdc_433018_fixture()
    s1, s2 = _sample_stage1_stage2(profile_match="oui")
    legal = evaluate_moroccan_legal_compliance(
        source_type="bdc",
        title=tender.title,
        line_texts=[x.designation for x in tender.line_items],
        dce_text=dce_bundle["files_included"][0]["text"],
    )
    docs = build_default_documentation_register(source_type="bdc", procurement_compliance=legal)
    econ = compute_v3_economics_and_decision(
        stage1=s1,
        stage2=s2,
        documentation=docs,
        procurement_compliance=legal,
        config=DEFAULT_AI_RUNTIME_CONFIG,
        tender=tender,
        payment_days=120,
        avg_bidders=5.0,
        target_margin_pct=25.0,
    )
    assert econ["line_costs"]
    assert econ["line_costs_ht_map"]
    assert len(econ["pricing_scenarios"]) == 3
    balanced = econ["recommended_price"]
    assert balanced["selling_price_ttc"] > balanced["selling_price_ht"]
    assert balanced["margin_pct"] == pytest.approx(25.0, abs=0.2)
    assert "expected_value" in econ
    assert "break_even_win_probability" in econ


@pytest.mark.asyncio
async def test_pipeline_runs_offline_with_mocked_stage_caller():
    tender, dce_bundle, similarity_data = _make_bdc_433018_fixture()
    s1, s2 = _sample_stage1_stage2(profile_match="oui")
    calls = []

    async def fake_stage_caller(**kwargs):
        calls.append(kwargs["model"])
        parsed = s1 if len(calls) == 1 else s2
        return {
            "model": kwargs["model"],
            "parsed": parsed,
            "input_tokens": 500,
            "output_tokens": 300,
            "thinking_tokens": 0,
            "cost_usd": 0.00017,
            "latency_ms": 120,
        }

    res = await run_v3_analysis_pipeline(
        tender=tender,
        source_type="bdc",
        ao_detail=None,
        buyer_name="OFPPT Oujda",
        dce_bundle=dce_bundle,
        similarity_data=similarity_data,
        profile=None,
        target_margin_pct=25.0,
        config=DEFAULT_AI_RUNTIME_CONFIG,
        stage_caller=fake_stage_caller,
    )
    assert len(calls) == 2
    assert res["input_tokens"] == 1000
    assert res["output_tokens"] == 600
    assert res["report"]["meta"]["schema_version"] == "3.0"
    assert len(res["report"]["full_report"]["sections"]) == 15


def test_v3_routes_and_feature_flag_resolution():
    import uuid

    t_id = uuid.uuid4()
    assert _resolve_engine_version(None, t_id, {"engine_version": "v2", "v3_enabled_tenants": []}) == "v2"
    assert _resolve_engine_version(None, t_id, {"engine_version": "v2", "v3_enabled_tenants": [str(t_id)]}) == "v3"
    assert _resolve_engine_version("v3", t_id, {"engine_version": "v2", "v3_enabled_tenants": []}) == "v3"
    assert _resolve_engine_version("v2", t_id, {"engine_version": "v3", "v3_enabled_tenants": [str(t_id)]}) == "v2"

    assert _verdict_for_brief("GO_WITH_CONDITIONS") == "STUDY"
    assert _verdict_for_brief("NO_GO") == "NO-GO"
    assert _verdict_for_brief("GO") == "GO"

    route_paths = {getattr(r, "path", "") for r in ai_auto_router.routes}
    assert "/api/tenders/{portal_id}/ai-v3/report" in route_paths
    assert "/api/tenders/{portal_id}/ai-v3/documents/{document_id}" in route_paths
    assert "/api/tenders/{portal_id}/ai-v3/manual-prompt" in route_paths
    assert "/api/admin/ai-v3/compare/{portal_id}" in route_paths
    assert OfferEvidenceDocument.__tablename__ == "offer_evidence_documents"


def test_manual_v3_prompt_keeps_full_cleaned_pdf_and_system_updates_contract():
    from src.engine.v3.prompts import build_manual_v3_context_block, build_manual_v3_prompt

    deadline = datetime.now(timezone.utc) + timedelta(hours=45)
    tender = SimpleNamespace(
        portal_id=433843,
        reference="26/2026/DRANEF-SM/SAF",
        title="Achat de produits d'entretien et de nettoyage DRANEF-SM",
        source_type="bdc",
        deadline_at=deadline,
        execution_location="AGADIR IDA OU TANANE",
        line_items=[
            SimpleNamespace(designation="Sacs poubelle 60L pack 30", quantity=100, unit="PACK", technical_specs=None),
            SimpleNamespace(designation="Papier hygiénique 3 plis pack 32", quantity=100, unit="PACK", technical_specs=None),
        ],
    )
    # PDF text without narrow clause keywords should STILL be preserved in full cleaned form
    dce_bundle = {
        "files_included": [
            {
                "filename": "Avis_d_achat_n_26-2026-DRANEF-SM-SAF.pdf",
                "role": "avis",
                "text": "Livraison à Agadir sous 15 jours calendaires. Estimation globale 36 500 MAD TTC. Contact: saf@dranef-sm.ma",
            }
        ],
        "files_skipped": [],
    }
    sim = {
        "similar_awards": [
            {"winner_name": "SORNECH", "amount_ttc": 1680, "devis_count": 9, "object": "Produits entretien"},
            {"winner_name": "BEN ALI", "amount_ttc": 3450, "devis_count": 6, "object": "Produits nettoyage"},
        ]
    }
    ctx = build_manual_v3_context_block(
        tender=tender,
        source_type="bdc",
        buyer_name="DRANEF Souss-Massa",
        dce_bundle=dce_bundle,
        similarity_data=sim,
        buyer_dossier={"art91_consumed_pct": 12.5, "art91_consumed_ttc": 62500, "art91_remaining_ttc": 437500},
        target_margin_pct=25.0,
        tjm_mad=1500.0,
    )
    prompt = build_manual_v3_prompt(ctx)

    # Full cleaned PDF content is preserved
    assert "36 500 MAD TTC" in prompt
    assert "saf@dranef-sm.ma" in prompt
    # Business context & scale warning present
    assert "Plafond Art. 91" in prompt
    assert "437,500 DH TTC" in prompt
    assert "1,500 MAD HT/jour" in prompt
    assert "ATTENTION ÉCHELLE" in prompt
    assert "Arrêté n° 1692-23" in prompt
    # Backward-compatible JSON contract for Bergag auto-import
    assert '"system_updates"' in prompt
    assert '"line_costs_ht"' in prompt
    assert '"logistics_ht"' in prompt
    assert '"documentation_register"' in prompt
    assert "Aucune clause exploitable extraite" not in prompt


@pytest.mark.asyncio
async def test_pipeline_accepts_hub_compliance_matrix_and_forwards_it():
    tender, dce_bundle, similarity_data = _make_bdc_433018_fixture()
    s1, s2 = _sample_stage1_stage2(profile_match="oui")
    calls = []

    async def fake_stage_caller(**kwargs):
        calls.append(kwargs["model"])
        parsed = s1 if len(calls) == 1 else s2
        return {
            "model": kwargs["model"],
            "parsed": parsed,
            "input_tokens": 100,
            "output_tokens": 100,
            "thinking_tokens": 0,
            "cost_usd": 0.0001,
            "latency_ms": 50,
        }

    hub_matrix = {
        "portal_id": 433018,
        "summary": {"total": 1, "compliant": 1},
        "v3_evidence_overrides": {},
    }
    res = await run_v3_analysis_pipeline(
        tender=tender,
        source_type="bdc",
        ao_detail=None,
        buyer_name="OFPPT Oujda",
        dce_bundle=dce_bundle,
        similarity_data=similarity_data,
        profile=None,
        target_margin_pct=25.0,
        config=DEFAULT_AI_RUNTIME_CONFIG,
        hub_compliance_matrix=hub_matrix,
        stage_caller=fake_stage_caller,
    )
    assert res["document_compliance_matrix"] is hub_matrix
    assert res["report"]["meta"]["schema_version"] == "3.0"


def test_bdc_with_avis_pdf_downgrades_false_missing_cps_blocker():
    from src.engine.v3.economics import compute_v3_economics_and_decision

    stage1 = {
        "blockers": [
            {
                "type": "spec_missing",
                "severity": "bloquant",
                "detail": "Absence du CPS et du BPDE complet.",
                "source": "PIECES_ABSENTES",
            }
        ],
        "coverage": {"files_read": ["Avis d'achat 71_25122026101720.PDF"], "gaps": ["CPS"]},
        "gate_inputs": {"profile_match": "oui", "regulatory_risk": "faible", "timeline_feasible": True},
        "conditional_docs": [],
    }
    stage2 = {
        "lines": [
            {"n": 1, "pu_ht_min": 40000, "pu_ht_likely": 50000, "pu_ht_max": 60000, "basis": "forfait", "source": "aucune", "confidence": "faible", "needs_quote": True}
        ]
    }
    tender = SimpleNamespace(
        portal_id=436726,
        source_type="bdc",
        line_items=[SimpleNamespace(designation="Pub ARTISWAY", quantity=1, unit="FORFAIT")],
    )
    econ = compute_v3_economics_and_decision(
        stage1=stage1,
        stage2=stage2,
        documentation={"submission_readiness": "READY", "eligibility_readiness": "READY"},
        procurement_compliance={"applicable_procedure": "Bon de Commande (Art. 91)"},
        config=DEFAULT_AI_RUNTIME_CONFIG,
        tender=tender,
        days_left=3.0,
        target_margin_pct=25.0,
    )
    # Must NOT become a false CRITICAL NO-GO P4 purely due to "Absence du CPS" on a BDC!
    assert econ["critical_blockers"] == []
    assert econ["verdict"] != "NO_GO"
    assert econ["priority_tier"] != "P4"
