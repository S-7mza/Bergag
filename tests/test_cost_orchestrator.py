"""Offline-first tests for Unified Cost Orchestrator, Wholesale Web Persistence, Cross-Tender Memory,
Canonical Indirects/Mixed TVA, and Strict Release Gate G2 (Phases 1–4)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import uuid

import pytest

from src.engine.agent.price_research import (
    lookup_tenant_historical_evidence,
    sanitize_grounded_offers,
    serialize_evidence,
)
from src.engine.v3.cost_grounding import extract_cost_grounding_plan
from src.engine.v3.cost_orchestrator import (
    apply_grounded_line_costs_to_bpde,
    build_cost_runtime_config,
    extract_non_synthetic_portal_line_items,
    run_unified_cost_orchestration,
)
from src.engine.v3.gates import evaluate_release_gates
from src.engine.v3.pricing_limits import compute_bpde_cost_rollup, sync_grounded_cost_from_bpde
from src.models.price_evidence import SupplierPriceEvidence
from src.models.tenant import DEFAULT_TENANT_ID


class _FakeScalars:
    def __init__(self, rows):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return _FakeScalars(self._rows)


class _InMemoryEvidenceSession:
    """Offline-first async session stub backed by an in-memory SupplierPriceEvidence list."""

    def __init__(self):
        self.rows: list[SupplierPriceEvidence] = []

    def add(self, obj):
        self.rows.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        pass

    async def execute(self, stmt):
        # Respect portal_id == X vs portal_id != X clauses from SQLAlchemy statement text
        sql_txt = str(stmt)
        params = {}
        try:
            compiled = stmt.compile()
            params = dict(compiled.params or {})
        except Exception:
            pass
        matched = []
        for r in self.rows:
            if "portal_id = " in sql_txt:
                pid_eq = params.get("portal_id_1")
                if pid_eq is not None and int(r.portal_id) != int(pid_eq):
                    continue
            if "portal_id != " in sql_txt:
                pid_ne = params.get("portal_id_1")
                if pid_ne is not None and int(r.portal_id) == int(pid_ne):
                    continue
            matched.append(r)
        return _FakeResult(matched)


@pytest.fixture
def mem_session():
    return _InMemoryEvidenceSession()


def test_build_cost_runtime_config_merges_profile_pricing_defaults():
    base_cfg = {"default_model": "gemini-3.5-flash-lite"}
    profile = SimpleNamespace(
        sector="cybersecurity",
        pricing_defaults=SimpleNamespace(
            internal_roles=["cybersecurity", "pmo"],
            certifications=["ISO 27001", "CISSP"],
            role_rate_card_ht={"cybersecurity": {"senior": 4500.0}},
            tjm_utilization_rate=0.75,
            tjm_overhead_pct=0.22,
            apply_wholesale_channel_bridge=True,
        ),
    )
    ao_detail = SimpleNamespace(estimation_mad=1_200_000.0)
    tender = SimpleNamespace(main_category="Services IT")

    cfg = build_cost_runtime_config(base_cfg, active_profile=profile, tender=tender, ao_detail=ao_detail, source_type="ao")
    assert cfg["internal_roles"] == ["cybersecurity", "pmo"]
    assert cfg["certifications"] == ["ISO 27001", "CISSP"]
    assert cfg["role_rate_card_ht"]["cybersecurity"]["senior"] == 4500.0
    assert cfg["sector"] == "cybersecurity"
    assert cfg["ao_estimation_mad"] == 1_200_000.0
    assert cfg["apply_wholesale_channel_bridge"] is True
    # Base config must not be mutated
    assert "internal_roles" not in base_cfg


def test_extract_non_synthetic_portal_line_items_skips_ao_placeholder_but_keeps_bdc():
    ao_tender = SimpleNamespace(
        title="Audit de sécurité informatique et fourniture de pare-feu",
        line_items=[
            SimpleNamespace(item_order=1, designation="Audit de sécurité informatique et fourniture de pare-feu", quantity=1, unit="F", technical_specs=None)
        ],
    )
    assert extract_non_synthetic_portal_line_items(ao_tender, source_type="ao") == []

    bdc_tender = SimpleNamespace(
        title="Fourniture de caméras IP",
        line_items=[
            SimpleNamespace(item_order=1, designation="Caméra IP Hikvision 5MP", quantity=10, unit="U", technical_specs="PoE IR 30m"),
            SimpleNamespace(item_order=2, designation="Câble réseau Cat6 FTP", quantity=5, unit="Rouleau", technical_specs="305m"),
        ],
    )
    bdc_items = extract_non_synthetic_portal_line_items(bdc_tender, source_type="bdc")
    assert len(bdc_items) == 2
    assert bdc_items[0]["designation"] == "Caméra IP Hikvision 5MP"


def test_apply_grounded_line_costs_respects_authority_hierarchy():
    bpde_lines = [
        {"ref": "1", "designation": "Pare-feu Fortinet 100F", "qty": 2, "unit": "U", "pu_ht": 25000.0, "pu_source": "manual_quote"},
        {"ref": "2", "designation": "Switch Cisco 24 ports", "qty": 4, "unit": "U", "pu_ht": 8000.0, "pu_source": "ai_estimate"},
        {"ref": "3", "designation": "Audit pentest externe & ISO 27001", "qty": 1, "unit": "F", "pu_ht": 30000.0, "pu_source": "ai_estimate"},
    ]
    grounded_cost = {
        "lines": [
            # Attempt to overwrite line 1 manual_quote -> MUST BE IGNORED
            {"item_order": 1, "ref": "1", "base_cost_ht": 99999.0, "evidence_tier": "GROUNDED_WEB", "web_sources": [{"verification_status": "GROUNDED_WEB"}]},
            # Line 2 grounded web wholesale -> MUST OVERWRITE ai_estimate (4 units * 5500 = 22000)
            {"item_order": 2, "ref": "2", "base_cost_ht": 22000.0, "low_cost_ht": 20000.0, "high_cost_ht": 24000.0, "evidence_tier": "GROUNDED_WEB", "web_sources": [{"verification_status": "GROUNDED_WEB"}]},
        ]
    }
    bpde_line_plans = {
        # Line 3 PDF 3D WBS -> MUST OVERWRITE ai_estimate directly!
        "3": {"ref": "3", "pu_ht_base": 84000.0, "pu_ht_low": 72000.0, "pu_ht_high": 98000.0, "total_jh_base": 20.0},
    }

    merged, stats = apply_grounded_line_costs_to_bpde(
        bpde_lines,
        grounded_cost=grounded_cost,
        bpde_line_plans=bpde_line_plans,
    )
    by_ref = {m["ref"]: m for m in merged}
    assert by_ref["1"]["pu_source"] == "manual_quote"
    assert by_ref["1"]["pu_ht"] == 25000.0
    assert by_ref["2"]["pu_source"] == "web_wholesale_grounded"
    assert by_ref["2"]["pu_ht"] == 5500.0
    assert by_ref["3"]["pu_source"] == "pdf_wbs_3d"
    assert by_ref["3"]["pu_ht"] == 84000.0
    assert stats["grounded_lines"] == 3


def test_sanitize_grounded_offers_preserves_price_tier_and_moq():
    offers = [
        {
            "supplier_name": "Jumia Maroc",
            "product_title": "Switch TP-Link 24 ports Gigabit",
            "model_ref": "TL-SG1024D",
            "match_type": "exact",
            "price_raw": 1200.0,
            "currency": "MAD",
            "tax_basis": "TTC",
            "price_tier": "b2c_retail",
            "moq": 5,
            "source_url": "https://www.jumia.ma/tp-link-tl-sg1024d",
            "source_kind": "moroccan_retailer",
        }
    ]
    cleaned = sanitize_grounded_offers(
        offers,
        grounding_urls={"https://www.jumia.ma/tp-link-tl-sg1024d"},
        query_ref="TP-Link TL-SG1024D",
    )
    assert len(cleaned) == 1
    assert cleaned[0]["price_tier"] == "b2c_retail"
    assert cleaned[0]["moq"] == 5
    assert cleaned[0]["price_ht_normalized"] == 1000.0


@pytest.mark.asyncio
async def test_cross_tender_tenant_historical_evidence_reuse(mem_session):
    row = SupplierPriceEvidence(
        id=uuid.uuid4(),
        tenant_id=DEFAULT_TENANT_ID,
        portal_id=409807,
        line_order=1,
        query_ref="Caméra IP Hikvision 5MP DS-2CD2155FWD",
        supplier_name="Distributeur Securite Maroc",
        product_title="Caméra IP dôme Hikvision 5MP PoE DS-2CD2155FWD",
        model_ref="DS-2CD2155FWD",
        match_type="exact",
        price_raw=950.0,
        currency="MAD",
        tax_basis="HT",
        price_ht_normalized=950.0,
        source_kind="authorized_distributor",
        price_tier="tier1_distributor",
        moq=10,
        verification_status="VERIFIED_QUOTE",
        is_selected=True,
        checked_at=datetime.now(timezone.utc),
    )
    mem_session.add(row)
    await mem_session.commit()

    ser = serialize_evidence(row)
    assert ser["price_tier"] == "tier1_distributor"
    assert ser["moq"] == 10

    hits = await lookup_tenant_historical_evidence(
        mem_session,
        tenant_id=DEFAULT_TENANT_ID,
        query_text="Fourniture Caméra IP Hikvision 5MP DS-2CD2155FWD",
        exclude_portal_id=410348,
    )
    assert len(hits) == 1
    assert hits[0]["price_ht_normalized"] == 950.0
    assert hits[0]["catalog_source_portal_id"] == 409807
    assert hits[0]["price_tier"] == "tier1_distributor"


def test_compute_bpde_cost_rollup_canonical_indirects_and_mixed_tva():
    bpde_lines = [
        {"ref": "1", "designation": "Équipement médical exonéré", "qty": 2, "pu_ht": 50000.0, "pu_source": "manual_quote", "tva_rate": 0.0},
        {"ref": "2", "designation": "Prestation installation", "qty": 1, "pu_ht": 100000.0, "pu_source": "pdf_wbs_3d", "tva_rate": 20.0},
    ]
    rollup = compute_bpde_cost_rollup(
        bpde_lines,
        tva_rate=20.0,
        payment_days=90,
        caution_provisoire_mad=5000.0,
        caution_definitive_pct=3.0,
        warranty_months=12,
        source_type="ao",
    )
    assert rollup["complete"] is True
    assert rollup["purchase_total_ht"] == 200000.0
    assert rollup["logistics_ht"] > 0.0
    assert rollup["caution_fee_ht"] > 75.0  # includes 3% caution définitive in addition to caution provisoire
    assert rollup["has_mixed_tva"] is True
    assert rollup["effective_tva_rate"] == 10.0
    assert rollup["grounded_spend_pct"] == 100.0
    assert rollup["ungrounded_top_lines"] == []
    # Mixed TVA (0% on 100k + 20% on 100k = 20k TVA on goods) MUST be lower than flat 20% (40k TVA)
    assert rollup["break_even_ttc"] < rollup["break_even_ht"] * 1.19


def test_gate_g2_blocks_ungrounded_ai_estimates_and_passes_grounded():
    base_report = {
        "regulatory_regime": {"regime_code": "DECREE_2_22_431", "award_mode": "moins_disant"},
        "commercial_analysis": {
            "price_status": "READY_FOR_REVIEW",
            "recommended_price": {"selling_price_ttc": 150000.0},
        },
        "pricing_limits": {
            "pricing_applicability": "APPLICABLE",
            "legal_low_ttc": 100000.0,
            "hard_ceiling_ttc": 200000.0,
            "bpde_lines": [{"ref": "1", "qty": 1, "pu_ht": 100000.0, "pu_source": "ai_estimate"}],
            "bpde_cost_rollup": {
                "complete": True,
                "grounded_spend_pct": 0.0,
                "ungrounded_top_lines": [{"ref": "1", "share_pct": 100.0}],
            },
        },
        "invariants": {"reconciled": True, "drifts": []},
    }
    res_ungrounded = evaluate_release_gates(base_report)
    assert res_ungrounded["gates"]["G2"]["status"] == "FAIL"
    assert "cost_basis_unverified" in res_ungrounded["gates"]["G2"]["assertions_failed"]
    assert "needs_quote_verification" in res_ungrounded["gates"]["G2"]["assertions_failed"]

    # Confidence of blind ai_estimate in sync_grounded_cost_from_bpde is capped at LOW (32)
    gc = sync_grounded_cost_from_bpde({}, base_report["pricing_limits"])
    assert gc["lines"][0]["price_confidence_level"] == "LOW"
    assert gc["lines"][0]["price_confidence_score"] == 32

    # Now ground >= 60% of spend with no single ungrounded line > 25% -> G2 PASSES!
    base_report["pricing_limits"]["bpde_cost_rollup"]["grounded_spend_pct"] = 85.0
    base_report["pricing_limits"]["bpde_cost_rollup"]["ungrounded_top_lines"] = [{"ref": "2", "share_pct": 15.0}]
    res_grounded = evaluate_release_gates(base_report)
    assert res_grounded["gates"]["G2"]["status"] == "PASS"


@pytest.mark.asyncio
async def test_extract_cost_grounding_plan_chunks_beyond_15_lines():
    calls = []

    async def fake_stage_caller(**kwargs):
        calls.append(kwargs)
        import json
        payload = json.loads(kwargs["user_payload"].split("DOSSIER_A_DECOMPOSER:\n", 1)[1])
        return {
            "parsed": {
                "lines": [{"item_order": li["item_order"], "archetype": "SKU_HARDWARE"} for li in payload["line_items"]]
            },
            "model": "fake",
            "input_tokens": 10,
            "output_tokens": 10,
            "cost_usd": 0.001,
            "latency_ms": 5,
        }

    items = [{"item_order": i, "designation": f"Article {i}", "quantity": 1, "unit": "U"} for i in range(1, 21)]
    res = await extract_cost_grounding_plan(
        title="Fourniture 20 articles IT",
        source_type="ao",
        line_items=items,
        config={},
        stage_caller=fake_stage_caller,
    )
    assert len(calls) == 2
    assert len(res["plan"]["lines"]) == 20


@pytest.mark.asyncio
async def test_run_unified_cost_orchestration_end_to_end_ao_no_overwrite(mem_session):
    # Pre-seed a Tier-2 verified catalog quote on a past tender (#409807)
    mem_session.add(
        SupplierPriceEvidence(
            id=uuid.uuid4(),
            tenant_id=DEFAULT_TENANT_ID,
            portal_id=409807,
            line_order=1,
            query_ref="Switch Cisco Catalyst 24P",
            supplier_name="Distributeur IT Maroc",
            product_title="Switch Cisco Catalyst 24P PoE",
            model_ref="C1000-24P",
            match_type="exact",
            price_raw=6000.0,
            currency="MAD",
            tax_basis="HT",
            price_ht_normalized=6000.0,
            source_kind="authorized_distributor",
            price_tier="tier1_distributor",
            verification_status="VERIFIED_QUOTE",
            is_selected=True,
            checked_at=datetime.now(timezone.utc),
        )
    )
    await mem_session.commit()

    # AO tender with 1 synthetic placeholder in t.line_items, but 2 real BPDE lines already extracted in pricing_limits
    tender = SimpleNamespace(
        portal_id=410999,
        title="Acquisition switchs et audit cybersécurité",
        main_category="IT & Cybersécurité",
        status="open",
        deadline_at=None,
        published_at=None,
        execution_place="Rabat",
        line_items=[
            SimpleNamespace(item_order=1, designation="Acquisition switchs et audit cybersécurité", quantity=1, unit="F", technical_specs=None)
        ],
    )
    ao_detail = SimpleNamespace(estimation_mad=350000.0, caution_provisoire_mad=5000.0)
    dce_bundle = {
        "files_included": [
            {
                "filename": "CPS.pdf",
                "role": "cps",
                "text": "Article 12: Lot 2 Audit cybersécurité pentest externe. Profil requis: Expert Cybersécurité Senior CISSP (15 JH).",
            }
        ]
    }
    report_v3 = {
        "pricing_limits": {
            "bpde_lines": [
                {"ref": "1", "designation": "Switch Cisco Catalyst 24P C1000-24P", "unit": "U", "qty": 10, "pu_ht": 9999.0, "pu_source": "ai_estimate"},
                {"ref": "2", "designation": "Audit cybersécurité pentest externe", "unit": "F", "qty": 1, "pu_ht": 15000.0, "pu_source": "ai_estimate"},
            ]
        },
        "commercial_analysis": {},
    }

    async def fake_stage_caller(**kwargs):
        sys_inst = kwargs.get("system_instruction") or ""
        if "COST_ARCHETYPE" in sys_inst or "DOSSIER_A_DECOMPOSER" in (kwargs.get("user_payload") or ""):
            return {
                "parsed": {
                    "lines": [
                        {"item_order": 1, "archetype": "SKU_HARDWARE", "web_query": "Switch Cisco C1000-24P"},
                        {"item_order": 2, "archetype": "EFFORT_WBS", "wbs_tasks": []},
                    ]
                },
                "model": "fake",
                "input_tokens": 50,
                "output_tokens": 50,
                "cost_usd": 0.001,
                "latency_ms": 10,
            }
        # PDF-grounded 3D WBS response for line 2
        return {
            "parsed": {
                "archetype": "EFFORT_WBS",
                "scope_summary": "Audit cybersécurité externe selon CPS Art. 12",
                "wbs_tasks": [
                    {
                        "phase": "Pentest & Audit",
                        "task": "Tests d'intrusion et rapport",
                        "role_specialty": "cybersecurity",
                        "seniority": "senior",
                        "sourcing_mode": "PARTNER_SUBCONTRACT",
                        "min_jh": 12,
                        "likely_jh": 15,
                        "max_jh": 20,
                    }
                ],
            },
            "model": "fake",
            "input_tokens": 50,
            "output_tokens": 50,
            "cost_usd": 0.001,
            "latency_ms": 10,
        }

    out = await run_unified_cost_orchestration(
        mem_session,
        tenant_id=DEFAULT_TENANT_ID,
        portal_id=410999,
        tender=tender,
        source_type="ao",
        ao_detail=ao_detail,
        dce_bundle=dce_bundle,
        report_v3=report_v3,
        base_cfg={"cost_grounding_enabled": True, "price_research_enabled": False},
        stage_caller=fake_stage_caller,
    )

    rep = out["report"]
    pl = rep["pricing_limits"]
    by_ref = {b["ref"]: b for b in pl["bpde_lines"]}
    # Line 1 reused Tier-2 catalog quote (6000 DH HT, NOT blind 9999 ai_estimate!)
    assert by_ref["1"]["pu_source"] == "tenant_catalog_quote"
    assert by_ref["1"]["pu_ht"] == 6000.0
    # Line 2 promoted PDF 3D WBS directly into bpde_lines & rollup (NOT blind 15000 ai_estimate!)
    assert by_ref["2"]["pu_source"] == "pdf_wbs_3d"
    assert by_ref["2"]["pu_ht"] > 40000.0
    # Rollup, recommended_price, and reconciliation all synced with 0 drift
    assert pl["bpde_cost_rollup"]["grounded_spend_pct"] == 100.0
    assert rep["commercial_analysis"]["recommended_price"]["selling_price_ttc"] > pl["bpde_cost_rollup"]["break_even_ttc"]
    drifts = (rep.get("invariants") or {}).get("drifts") or []
    assert not any("bpde_rollup_sum_drift" in str(d) or "hard_floor_drift" in str(d) for d in drifts)
