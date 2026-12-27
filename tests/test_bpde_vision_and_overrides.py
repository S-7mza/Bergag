"""Offline unit tests for surgical Vision BPDE verification and override propagation."""

from types import SimpleNamespace

import pytest

from src.engine.v3.bpde_vision import build_bpde_diff, extract_bpde_via_gemini_vision, parse_pages_spec
from src.engine.v3.pricing_limits import compute_pricing_limits


def test_parse_pages_spec_handles_lists_ranges_and_bounds():
    assert parse_pages_spec("10, 11", 15) == [10, 11]
    assert parse_pages_spec("10-12, 99, 0", 15) == [10, 11, 12]
    assert parse_pages_spec("1-10", 15) == [1, 2, 3, 4, 5, 6]  # hard cap at 6 pages
    assert parse_pages_spec("", 15) == []


def test_build_bpde_diff_classifies_fill_update_match_and_still_missing():
    current = [
        {"ref": "BPDE01-P1", "designation": "Entretien systématique ponts bascules", "qty": None, "qty_ocr_status": "ambiguous"},
        {"ref": "BPDE02-P1", "designation": "Entretien systématique entrepôts", "qty": 12.0, "qty_ocr_status": "ok"},
        {"ref": "BPDE02-P5", "designation": "Réparation et Dépannage", "qty": 14.0, "qty_ocr_status": "ok"},
        {"ref": "BPDE02-P7", "designation": "Kit indicateur BREHM", "qty": None, "qty_ocr_status": "missing_verify_pdf"},
    ]
    vision = [
        {"ref": "BPDE01-P1", "page": 10, "designation": "Entretien systématique ponts bascules", "unit": "Intervention", "qty": 36, "status": "ok", "confidence": "high"},
        {"ref": "BPDE02-P1", "page": 11, "designation": "Entretien systématique entrepôts", "unit": "Intervention", "qty": 12, "status": "ok", "confidence": "high"},
        {"ref": "BPDE02-P5", "page": 11, "designation": "Réparation et Dépannage", "unit": "Intervention", "qty": 16, "status": "ok", "confidence": "medium"},
        {"ref": "BPDE02-P7", "page": 11, "designation": "Kit indicateur BREHM", "unit": None, "qty": None, "status": "illegible", "confidence": "low"},
    ]
    diff = build_bpde_diff(current, vision)
    by_ref = {d["ref"]: d for d in diff}
    assert by_ref["BPDE01-P1"]["change_type"] == "fill_missing"
    assert by_ref["BPDE01-P1"]["vision_qty"] == 36.0
    assert by_ref["BPDE02-P1"]["change_type"] == "match"
    assert by_ref["BPDE02-P5"]["change_type"] == "update_qty"
    assert by_ref["BPDE02-P7"]["change_type"] == "still_missing"


def test_pricing_limits_applies_verified_overrides_and_clears_alerts():
    ocr_text = """
BORDEREAU DES PRIX-DETAIL ESTIMATIF N°02
Désignation de la prestation Unité Quantité
1 Entretien systématique pont bascule Intervention 12
2 Fourniture de Kit indicateur BREHM pour pèse-Palette
(Signature et cachet du concurrent)
"""
    overrides = [
        {"ref": "BPDE02-P2", "unit": "U", "qty": 2.0, "page": 11, "source": "vision_ai", "verified_at": "2026-12-27T20:00:00Z"},
    ]
    pl = compute_pricing_limits(
        source_type="ao",
        title="Entretien ponts bascules",
        main_category="Services",
        ao_detail=SimpleNamespace(estimation_mad=563880.0),
        dce_text=ocr_text,
        llm_evidence={"missing_or_ambiguous_fields": ["BPDE détaillé manquant dans le DCE initial"]},
        bpde_overrides=overrides,
    )
    assert pl["source_tags"]["bpde_lines"] == "VERIFIED_OVERRIDE"
    assert pl["bpde_overrides_count"] == 1
    by_ref = {b["ref"]: b for b in pl["bpde_lines"]}
    assert by_ref["BPDE02-P2"]["qty"] == 2.0
    assert by_ref["BPDE02-P2"]["unit"] == "U"
    assert by_ref["BPDE02-P2"]["qty_ocr_status"] == "verified_vision"
    assert by_ref["BPDE02-P2"]["page"] == 11
    assert pl["bpde_missing_qty_alerts"] == []


@pytest.mark.asyncio
async def test_extract_bpde_via_gemini_vision_uses_injected_caller():
    async def _fake_caller(*, page_images, model, config):
        return {
            "model": "fake-vision",
            "pages_scanned": [p for p, _ in page_images],
            "rows": [{"ref": "BPDE01-P4", "page": 10, "designation": "Kit Mettler", "unit": "U", "qty": 1, "status": "ok"}],
            "cost_usd": 0.0004,
        }

    res = await extract_bpde_via_gemini_vision(page_images=[(10, b"png")], vision_caller=_fake_caller)
    assert res["pages_scanned"] == [10]
    assert res["rows"][0]["qty"] == 1


def test_build_bpde_diff_repairs_duplicate_page_refs():
    current = [
        {"ref": "BPDE01-P1", "designation": "Entretien", "qty": None, "qty_ocr_status": "ambiguous"},
        {"ref": "BPDE01-P2", "designation": "Etalonnage", "qty": None, "qty_ocr_status": "ambiguous"},
    ]
    vision = [
        {"ref": "BPDE01-P11", "page": 11, "designation": "Entretien", "unit": "Intervention", "qty": 36, "status": "ok"},
        {"ref": "BPDE01-P11", "page": 11, "designation": "Etalonnage", "unit": "Intervention", "qty": 6, "status": "ok"},
    ]
    diff = build_bpde_diff(current, vision)
    assert [d["ref"] for d in diff] == ["BPDE01-P1", "BPDE01-P2"]
    assert [d["vision_qty"] for d in diff] == [36.0, 6.0]
    assert all(d["change_type"] == "fill_missing" for d in diff)


def test_bpde_cost_rollup_flips_floor_only_when_all_user_quoted():
    ocr_text = """
BORDEREAU DES PRIX-DETAIL ESTIMATIF N°02
Désignation de la prestation Unité Quantité
1 Entretien systématique Intervention 10
2 Fourniture kit U 1
(Signature et cachet du concurrent)
"""
    # Partial quote -> NOT reliable break-even
    pl_part = compute_pricing_limits(
        source_type="ao",
        title="Entretien ponts bascules",
        main_category="Services",
        ao_detail=SimpleNamespace(estimation_mad=563880.0, caution_provisoire_mad=14000.0),
        dce_text=ocr_text,
        bpde_overrides=[{"ref": "BPDE02-P1", "qty": 10, "pu_ht": 3000, "pu_source": "manual_quote", "source": "manual_user"}],
    )
    assert pl_part["economic_floor_reliable"] is False
    assert pl_part["source_tags"]["economic_floor"] == "PARTIAL_BPDE_QUOTES"
    assert pl_part["bpde_cost_rollup"]["purchase_total_ht"] == 30000.0

    # Complete AI estimate -> indicative only (economic_floor_reliable stays False)
    pl_ai = compute_pricing_limits(
        source_type="ao",
        title="Entretien ponts bascules",
        main_category="Services",
        ao_detail=SimpleNamespace(estimation_mad=563880.0, caution_provisoire_mad=14000.0),
        dce_text=ocr_text,
        bpde_overrides=[
            {"ref": "BPDE02-P1", "qty": 10, "pu_ht": 3000, "pu_source": "ai_estimate", "source": "vision_ai"},
            {"ref": "BPDE02-P2", "qty": 1, "pu_ht": 100000, "pu_source": "ai_estimate", "source": "vision_ai"},
        ],
    )
    assert pl_ai["economic_floor_reliable"] is False
    assert pl_ai["source_tags"]["economic_floor"] == "AI_BPDE_ESTIMATE"
    assert pl_ai["bpde_cost_rollup"]["purchase_total_ht"] == 130000.0

    # Complete user-quoted BPDE -> flips floor reliable + plots break_even_pct on bar!
    pl_full = compute_pricing_limits(
        source_type="ao",
        title="Entretien ponts bascules",
        main_category="Services",
        ao_detail=SimpleNamespace(estimation_mad=563880.0, caution_provisoire_mad=14000.0),
        dce_text=ocr_text,
        bpde_overrides=[
            {"ref": "BPDE02-P1", "qty": 10, "pu_ht": 20000, "pu_source": "manual_quote", "source": "manual_user"},
            {"ref": "BPDE02-P2", "qty": 1, "pu_ht": 180000, "pu_source": "manual_quote", "source": "manual_user"},
        ],
    )
    assert pl_full["economic_floor_reliable"] is True
    assert pl_full["source_tags"]["economic_floor"] == "VERIFIED_BPDE_QUOTES"
    assert pl_full["bar"]["break_even_pct"] is not None
    assert pl_full["profitability_status"] == "VIABLE"


@pytest.mark.asyncio
async def test_reprice_bpde_lines_skips_user_quoted_rows():
    from src.engine.v3.pipeline import reprice_bpde_lines_with_stage2

    called_payloads = []

    async def _fake_stage2(**kwargs):
        called_payloads.append(kwargs["user_payload"])
        return {
            "model": "fake-s2",
            "parsed": {"lines": [{"n": 2, "pu_ht_likely": 50000, "basis": "marché", "confidence": "moyenne", "needs_quote": True}]},
            "input_tokens": 10,
            "output_tokens": 10,
            "cost_usd": 0.0001,
            "latency_ms": 50,
        }

    res = await reprice_bpde_lines_with_stage2(
        bpde_lines=[
            {"ref": "BPDE01-P1", "designation": "Entretien", "unit": "Intervention", "qty": 36, "pu_ht": 1200, "pu_source": "manual_quote"},
            {"ref": "BPDE01-P4", "designation": "Kit Mettler", "unit": "U", "qty": 1},
        ],
        title="Ponts bascules",
        buyer_name="Casablanca Prestations",
        config={},
        stage_caller=_fake_stage2,
    )
    assert len(res["line_estimates"]) == 1
    assert res["line_estimates"][0]["ref"] == "BPDE01-P4"
    assert res["line_estimates"][0]["pu_ht"] == 50000.0
    assert "BPDE01-P1" not in called_payloads[0]
