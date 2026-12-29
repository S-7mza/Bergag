"""Oracle & negative regression tests for AO/BDC BPDE extraction and pricing methodology fixes (P0–P2)."""

from __future__ import annotations

import io
import zipfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest
from docx import Document

from src.engine.ai_runner import select_critical_dce_excerpts
from src.engine.bid_prep import resolve_authoritative_bpde_items
from src.engine.cost_estimator import CostEstimator
from src.engine.pricing_math import compute_canonical_indirects_ht, compute_per_line_tva
from src.engine.v3.bpde_vision import (
    compare_portal_vs_pdf_bpde,
    get_pdf_page_count,
    pick_all_bpde_pdfs_from_zip,
    render_pdf_pages_png,
)
from src.engine.v3.legal_morocco import simulate_art44_reference_price
from src.engine.v3.pipeline import reprice_bpde_lines_with_stage2
from src.engine.v3.pricing_limits import (
    _extract_bpde_lines_deterministic,
    compute_pricing_limits,
    extract_bpde_from_structured_tables,
    is_synthetic_ao_placeholder_line_items,
    sync_commercial_analysis_from_bpde,
    sync_grounded_cost_from_bpde,
)
from src.engine.v3.reconcile import reconcile_v3_report, validate_report_invariants
from src.scraper.attachment_worker import AttachmentWorker


def test_p1_structured_xlsx_and_docx_bpde_extraction_exact_equality():
    worker = AttachmentWorker()

    # 1. Native XLSX BPDE with footer formulas
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "BPDE"
    ws.append(["BORDEREAU DES PRIX - DETAIL ESTIMATIF"])
    ws.append(["N° Prix", "Désignation", "Unité", "Quantité", "TVA", "PU HT"])
    ws.append(["1", "Serveur rack 2U Xeon", "U", 4, "20%", ""])
    ws.append(["2", "Câble fibre OM4", "ML", 1200, "20%", ""])
    ws.append(["3", "Formation sur site", "J/H", 10, "20%", ""])
    ws.append(["", "TOTAL HT", "", "", "", "=SUM(F3:F5)"])
    ws.append(["", "TVA 20%", "", "", "", "=F6*0.2"])
    ws.append(["", "TOTAL TTC", "", "", "", "=F6+F7"])
    xbuf = io.BytesIO()
    wb.save(xbuf)
    xz = io.BytesIO()
    with zipfile.ZipFile(xz, "w") as zf:
        zf.writestr("BPDE_IT.xlsx", xbuf.getvalue())
    xres = worker.extract_from_zip_bytes(xz.getvalue(), allow_ocr=False)
    x_rows = extract_bpde_from_structured_tables(xres.combined_tables, dce_text=xres.combined_text)
    assert len(x_rows) == 3
    assert [(r["ref"], r["unit"], r["qty"], r["tva_rate"]) for r in x_rows] == [
        ("P1", "U", 4.0, 20.0),
        ("P2", "ML", 1200.0, 20.0),
        ("P3", "J/H", 10.0, 20.0),
    ]

    # 2. Native DOCX BPDE with sub-numbering (1.1, 1.2, 2.1)
    doc = Document()
    doc.add_heading("BORDEREAU DES PRIX - DETAIL ESTIMATIF", level=1)
    tbl = doc.add_table(rows=1, cols=4)
    for i, h in enumerate(["N°", "Désignation", "Unité", "Quantité"]):
        tbl.rows[0].cells[i].text = h
    for vals in [("1.1", "Terrassement", "M3", "450"), ("1.2", "Béton armé", "M3", "120"), ("2.1", "Installation chantier", "F", "1")]:
        cells = tbl.add_row().cells
        for i, v in enumerate(vals):
            cells[i].text = v
    dbuf = io.BytesIO()
    doc.save(dbuf)
    dz = io.BytesIO()
    with zipfile.ZipFile(dz, "w") as zf:
        zf.writestr("CPS_Travaux.docx", dbuf.getvalue())
    dres = worker.extract_from_zip_bytes(dz.getvalue(), allow_ocr=False)
    assert "Terrassement" in dres.combined_text
    d_rows = _extract_bpde_lines_deterministic(dres.combined_text)
    assert [(r["ref"], r["unit"], r["qty"]) for r in d_rows] == [
        ("P1.1", "M3", 450.0),
        ("P1.2", "M3", 120.0),
        ("P2.1", "F", 1.0),
    ]


def test_p1_large_bpde_no_lot_hijack_and_column_separated_it_ocr():
    lines = ["BORDEREAU DES PRIX - DETAIL ESTIMATIF", "N° Désignation Unité Quantité"]
    for i in range(1, 31):
        unit = ["U", "F", "J/H", "M2", "ML", "L", "Kg", "Boîte", "Poste", "Kit"][(i - 1) % 10]
        lines.append(f"{i} Poste technique lot 1 équipement référence ART-{i:03d} conforme CPS {unit} {i * 5}")
    big_txt = "\n".join(lines)
    rows = _extract_bpde_lines_deterministic(big_txt)
    assert len(rows) == 30
    assert rows[21]["qty"] == 110.0 and rows[21]["unit"] == "F"
    assert rows[29]["qty"] == 150.0 and rows[29]["unit"] == "Kit"

    excerpts, _ = select_critical_dce_excerpts(
        {"files_included": [{"filename": "BPDE.pdf", "role": "bpde", "text": big_txt}]},
        max_chars=6000,
    )
    assert sum(1 for i in range(1, 31) if f"ART-{i:03d}" in excerpts) == 30

    col_ocr = """BORDEREAU DES PRIX - DETAIL ESTIMATIF N° 01
Désignation de la prestation
1 Poste de travail PC Core i7 16Go SSD 512Go
2 Ecran LED 27 pouces IPS
3 Onduleur Online 3000 VA
Unité Quantité
U 25
U 25
U 3
"""
    col_rows = _extract_bpde_lines_deterministic(col_ocr)
    assert len(col_rows) == 3
    assert [(r["unit"], r["qty"]) for r in col_rows] == [("U", 25.0), ("U", 25.0), ("U", 3.0)]


def test_p1_bdc_portal_vs_pdf_conflict_and_pymupdf_vision_fallback():
    conflicts = compare_portal_vs_pdf_bpde(
        [{"item_order": 1, "designation": "Camera 5MP", "quantity": 14.0}],
        [{"ref": "P1", "designation": "Camera 5MP", "qty": 16.0}],
    )
    assert len(conflicts) == 1
    assert conflicts[0]["type"] == "PORTAL_PDF_CONFLICT"
    assert conflicts[0]["portal_value"] == 14.0 and conflicts[0]["pdf_value"] == 16.0

    # Verify PyMuPDF fallback works on real fixture ZIP without pypdfium2
    zpath = Path("tests/fixtures/sample_409807.zip")
    if zpath.exists():
        pdfs = pick_all_bpde_pdfs_from_zip(zpath)
        assert len(pdfs) == 1
        assert get_pdf_page_count(pdfs[0][1]) == 2
        imgs = render_pdf_pages_png(pdfs[0][1], [1], dpi=100)
        assert len(imgs) == 1 and imgs[0][1].startswith(b"\x89PNG")


def test_p1_synthetic_ao_placeholder_detection():
    placeholder = [SimpleNamespace(designation="Acquisition de serveurs", unit="F", quantity=1.0)]
    assert is_synthetic_ao_placeholder_line_items(placeholder, source_type="ao", title="Acquisition de serveurs") is True
    assert is_synthetic_ao_placeholder_line_items(placeholder, source_type="bdc", title="Acquisition de serveurs") is False
    real_bpde = [
        SimpleNamespace(designation="Serveur 2U", unit="U", quantity=4.0),
        SimpleNamespace(designation="Switch 48p", unit="U", quantity=2.0),
    ]
    assert is_synthetic_ao_placeholder_line_items(real_bpde, source_type="ao", title="Acquisition de serveurs") is False


def test_p0_floor_convergence_triangulation_export_margin_and_invariants():
    ao_det = SimpleNamespace(
        estimation_mad=150000.0,
        caution_provisoire_mad=3000.0,
        procedure_type="AOO",
        attribution_mode="Offre la mieux-disante",
    )
    # 1. Converged hard_floor_ttc >= economic_break_even_ttc + zero invariants drift
    pl = compute_pricing_limits(
        source_type="ao",
        title="Fourniture serveur rack",
        main_category="Fournitures",
        ao_detail=ao_det,
        dce_text="Décret n° 2-22-431. Cautionnement définitif 3%. Retenue de garantie 7%. Délai de garantie 12 mois.",
        bpde_overrides=[{"ref": "P1", "designation": "Serveur rack", "unit": "U", "qty": 1, "pu_ht": 85000.0, "pu_source": "manual_quote", "source": "manual_user"}],
        target_margin_pct=25.0,
    )
    assert pl["hard_floor_ttc"] >= pl["economic_break_even_ttc"]
    assert pl["art44_reference_price"]["applicable"] is True
    assert pl["art44_reference_price"]["reference_price_low_ttc"] == 138750.0
    assert pl["art44_reference_price"]["reference_price_high_ttc"] == 150000.0

    # 2. Healthy 25% GM bid (85k purchase -> ~144.7k TTC vs 150k EMO) is ALIGNED
    gc_ok = sync_grounded_cost_from_bpde({}, pl)
    assert gc_ok["triangulation_status"] == "ALIGNED"

    # 3. Unprofitable / excessive bid (125k purchase -> ~212.8k TTC > +20% Art.44) is DIVERGENT_HIGH
    pl_hi = compute_pricing_limits(
        source_type="ao",
        title="Fourniture serveur rack",
        main_category="Fournitures",
        ao_detail=ao_det,
        dce_text="Décret n° 2-22-431.",
        bpde_overrides=[{"ref": "P1", "designation": "Serveur rack", "unit": "U", "qty": 1, "pu_ht": 125000.0, "pu_source": "manual_quote", "source": "manual_user"}],
        target_margin_pct=25.0,
    )
    gc_hi = sync_grounded_cost_from_bpde({}, pl_hi)
    assert gc_hi["triangulation_status"] == "DIVERGENT_HIGH"

    # 4. Invariants catch synthetic stale hard_floor_ttc
    ca = sync_commercial_analysis_from_bpde({"win_probability": 0.2, "expected_value": 5000.0}, pl)
    rep = reconcile_v3_report({"meta": {"portal_id": 999}, "opportunity": {"submission_deadline": "2027-01-15"}, "commercial_analysis": ca, "decision": {"verdict": "GO"}}, pl)
    assert validate_report_invariants(rep) == []
    rep_broken = {**rep, "pricing_limits": {**pl, "hard_floor_ttc": pl["economic_break_even_ttc"] - 2000.0}}
    assert any("hard_floor_drift" in e for e in validate_report_invariants(rep_broken))

    # 5. Export applies margin for purchase_cost_ht / ai_estimate rows
    prep_purchase = {
        "sourcing_items": [],
        "analysis_meta": {
            "pricing_override": {"target_margin_pct": 25.0, "margin_basis": "markup"},
            "bpde_overrides": [
                {"ref": "P1", "designation": "Serveur", "unit": "U", "qty": 1, "pu_ht": 100000.0, "price_kind": "purchase_cost_ht"},
            ],
        },
    }
    exp_rows = resolve_authoritative_bpde_items(prep_purchase)
    assert exp_rows[0]["buy_price_ht"] == 100000.0
    assert exp_rows[0]["sell_price_ht"] == 125000.0


def test_p2_per_line_tva_canonical_indirects_budget_margin_basis_and_art44():
    # Mixed TVA (0% + 10% + 20%)
    tva_res = compute_per_line_tva([
        {"line_sell_ht": 10000, "tva_rate": 0},
        {"line_sell_ht": 10000, "tva_rate": 10},
        {"line_sell_ht": 10000, "tva_rate": 20},
    ])
    assert tva_res["total_ht"] == Decimal("30000.00")
    assert tva_res["total_tva_mad"] == Decimal("3000.00")
    assert tva_res["total_ttc"] == Decimal("33000.00")
    assert tva_res["has_mixed_tva"] is True

    # Canonical Decimal indirects
    ind = compute_canonical_indirects_ht(
        direct_base_cost_ht=100000,
        source_type="ao",
        payment_days=90,
        warranty_months=12,
        caution_provisoire_mad=3000,
        caution_definitive_pct=3,
        retenue_garantie_pct=7,
    )
    assert ind["total_indirects_ht"] == (
        ind["logistics_ht"] + ind["bfr_financing_ht"] + ind["guarantee_fees_ht"] + ind["warranty_reserve_ht"]
    )

    # CostEstimator honors margin_basis='margin' in BUDGET_ALLOCATION_SCENARIO
    ce_m = CostEstimator.estimate_tender(
        portal_id=123,
        source_type="ao",
        title="Fourniture serveur",
        line_items=[],
        ao_estimation_mad=120000.0,
        target_margin_pct=25.0,
        margin_basis="margin",
    )
    # 120k TTC / 1.2 = 100k HT sell; at 25% gross margin -> 75k HT cost (NOT 80k markup!)
    assert ce_m["base_cost_ht"] == 75000.0
    assert ce_m["selling_price_ht"] == 100000.0

    # Art. 44 Prix de Référence for STUDIES is NOT_APPLICABLE_STUDY_ROUTE
    ref_study = simulate_art44_reference_price(1000000.0, contract_category="STUDIES")
    assert ref_study["applicable"] is False and ref_study["reason"] == "NOT_APPLICABLE_STUDY_ROUTE"


@pytest.mark.asyncio
async def test_p2_stage2_reprice_does_not_leak_buyer_emo():
    captured_payloads = []

    async def _fake_caller(**kwargs):
        captured_payloads.append(kwargs["user_payload"])
        return {"parsed": {"lines": [{"n": 1, "pu_ht_likely": 5000.0, "basis": "catalogue"}]}, "input_tokens": 10, "output_tokens": 10, "cost_usd": 0.0, "latency_ms": 1}

    await reprice_bpde_lines_with_stage2(
        bpde_lines=[{"ref": "P1", "designation": "Serveur", "unit": "U", "qty": 2}],
        title="Fourniture serveurs",
        buyer_name="Ministère X",
        estimation_mad_ttc=999999.0,
        config={},
        stage_caller=_fake_caller,
    )
    assert len(captured_payloads) == 1
    assert "999999" not in captured_payloads[0]
    assert "ESTIMATION MO TTC" not in captured_payloads[0]
