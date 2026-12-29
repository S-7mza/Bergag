"""Offline regression tests for the 5 S0/S1 fixes from docs/audits/presales_e2e_audit_2026-12-29.md."""

from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook


def _long_spec_tender():
    huge_spec = (
        "Switch Aruba Instant On 1830 48G 4SFP (JL814A) — "
        + " | ".join(
            f"Port {i}: Gigabit Ethernet IEEE 802.3ab/u/z auto-negotiation, VLAN 802.1Q, QoS DSCP, PoE+ 802.3at classe 4, protection surtension, garantie constructeur limitée à vie"
            for i in range(1, 30)
        )
    )
    return SimpleNamespace(
        portal_id=438182,
        source_type="bdc",
        reference="205FCT-FSAC/2026",
        title="Travaux d'installation et de mise à niveau des infrastructures réseaux et fibre optique",
        buyer=SimpleNamespace(official_name="Faculté des Sciences Aïn Chock", name_raw="FSAC"),
        execution_location="Casablanca",
        deadline_at=datetime.now(timezone.utc) + timedelta(days=2),
        portal_url="https://www.marchespublics.gov.ma",
        line_items=[
            SimpleNamespace(
                item_order=1,
                designation=huge_spec,
                technical_specs=huge_spec,
                quantity=4,
                unit="U",
                tva_rate=20.0,
            ),
            SimpleNamespace(
                item_order=2,
                designation="Fibre optique OM3 blindée avec soudure et rapport OTDR",
                technical_specs="6 brins multimode 50/125 µm, gaine anti-rongeur LSZH, tirage + fusion + recette",
                quantity=70,
                unit="ML",
                tva_rate=20.0,
            ),
        ],
        ao_detail=None,
    )


def _sample_company():
    return {
        "raison_social": "SEDBEIT SARL",
        "ice": "003859171000074",
        "rc": "123456",
        "rc_ville": "Casablanca",
        "ville": "Casablanca",
        "adresse": "5 Rue Ennoussour, RDC",
        "email": "info@sedbeit.ma",
        "tel": "0522000000",
        "rib": "007780000123456789012345",
        "patente": "12345678",
        "cnss": "1234567",
        "identifiant_fiscal": "12345678",
        "representant_cin": "BK123456",
        "representant_qualite": "Gérant",
        "nom": "Test",
        "prenom": "User",
    }


def test_fix1_pdf_long_rows_no_layout_error_and_pack_zip():
    from src.engine.bid_prep import build_initial_preparation
    from src.engine.doc_generator import (
        generate_complete_bid_pack_zip,
        generate_devis_docx,
        generate_portal_pdf,
    )
    from docx import Document

    tender = _long_spec_tender()
    prep = build_initial_preparation(tender, None)
    prep["sourcing_items"][0]["buy_price_ht"] = 3900.0
    prep["sourcing_items"][0]["margin_pct"] = 18.0
    prep["sourcing_items"][1]["buy_price_ht"] = 145.0
    prep["sourcing_items"][1]["margin_pct"] = 18.0
    company = _sample_company()

    # Deduplication check in DOCX: identical designation & specs must NOT appear twice
    docx_bytes = generate_devis_docx(tender, prep, company, final=False)
    cell_txt = Document(io.BytesIO(docx_bytes)).tables[-1].rows[1].cells[1].text
    assert cell_txt.count("Port 29:") == 1

    # Previously crashed with ReportLab LayoutError (> 744.85 pt frame height)
    devis_pdf = generate_portal_pdf("devis", tender, prep, company, final=False)
    assert devis_pdf.startswith(b"%PDF") and len(devis_pdf) > 2000

    tech_pdf = generate_portal_pdf("technique", tender, prep, company, final=False)
    assert tech_pdf.startswith(b"%PDF") and len(tech_pdf) > 2000

    pack_zip = generate_complete_bid_pack_zip(tender, prep, company, final=False)
    assert pack_zip[:2] == b"PK" and len(pack_zip) > 5000


def test_fix1_xlsx_live_tva_ttc_and_margin_formulas():
    from src.engine.bid_prep import build_initial_preparation
    from src.engine.doc_generator import generate_devis_xlsx, generate_internal_pricing_xlsx

    tender = _long_spec_tender()
    prep = build_initial_preparation(tender, None)
    prep["sourcing_items"][0]["buy_price_ht"] = 3900.0
    prep["sourcing_items"][0]["margin_pct"] = 18.0
    prep["sourcing_items"][1]["buy_price_ht"] = 145.0
    prep["sourcing_items"][1]["margin_pct"] = 18.0
    company = _sample_company()

    wb = load_workbook(io.BytesIO(generate_devis_xlsx(tender, prep, company, final=False)), data_only=False)
    ws = wb.active
    # Identical spec deduplicated to "Conforme CPS"
    assert ws.cell(row=7, column=3).value == "Conforme CPS"
    # Row 10 = TOTAL HT, Row 11 = TOTAL TVA, Row 12 = TOTAL TTC
    assert str(ws.cell(row=10, column=8).value).startswith("=SUM(")
    assert "SUMPRODUCT" in str(ws.cell(row=11, column=8).value)
    assert str(ws.cell(row=12, column=9).value) == "=H10+H11"

    wb_int = load_workbook(io.BytesIO(generate_internal_pricing_xlsx(tender, prep, company)), data_only=False)
    ws_int = wb_int.active
    margin_row = next(
        r for r in range(1, ws_int.max_row + 1)
        if str(ws_int.cell(row=r, column=9).value or "") == "MARGE NETTE HT"
    )
    assert str(ws_int.cell(row=margin_row, column=11).value).startswith("=SUM(")


def test_fix2_and_fix4_dedicated_ai_queue_and_awaited_notification():
    from src.core.redis_bus import QUEUE_AI

    assert QUEUE_AI == "arq:queue:ai"
    arq_src = Path("src/workers/arq_worker.py").read_text(encoding="utf-8")
    assert "class AiWorkerSettings" in arq_src
    assert "queue_name = QUEUE_AI" in arq_src
    fast_block = arq_src.split("class AiWorkerSettings")[0]
    assert "task_run_ai_auto_server" not in fast_block.split("class FastWorkerSettings")[1]

    ai_auto_src = Path("src/api/routes/ai_auto.py").read_text(encoding="utf-8")
    assert "queue_name=QUEUE_AI" in ai_auto_src

    compose_src = Path("docker-compose.yml").read_text(encoding="utf-8")
    assert "worker-ai:" in compose_src and "AiWorkerSettings" in compose_src

    srv_src = Path("src/engine/v3/server_run.py").read_text(encoding="utf-8")
    assert "await _notify_run_finished(" in srv_src
    assert "asyncio.create_task(\n                _notify_run_finished(" not in srv_src


def test_fix3_feed_active_alias_and_collapsed_subqueries():
    feed_src = Path("src/api/routes/feed.py").read_text(encoding="utf-8")
    assert 'status: Optional[str] = Query(None' in feed_src
    assert 'if status_alias in ("active", "open"' in feed_src
    assert "buyer_match_subq = select(Buyer.id)" in feed_src
    assert "line_match_subq = select(LineItem.tender_id)" in feed_src
    assert "if is_open_only_q:\n                    stmt = stmt.where(Tender.deadline_at > now)" in feed_src


def test_fix5_money_and_economics_expose_both_margin_and_markup():
    from src.engine.money import compute_financials

    items_mk = [{"quantity": 1, "buy_price_ht": 10000, "margin_pct": 25, "tva_rate": 20}]
    res_mk = compute_financials(items_mk)
    assert res_mk["margin_basis"] == "markup"
    assert res_mk["total_sell_ht"] == 12500.0
    assert res_mk["markup_pct"] == 25.0
    assert res_mk["gross_margin_pct"] == 20.0
    assert res_mk["margin_pct"] == 25.0

    items_mg = [{"quantity": 1, "buy_price_ht": 10000, "margin_pct": 25, "tva_rate": 20}]
    res_mg = compute_financials(items_mg, analysis_meta={"pricing_override": {"margin_basis": "margin"}})
    assert res_mg["margin_basis"] == "margin"
    assert res_mg["total_sell_ht"] == 13333.33
    assert res_mg["gross_margin_pct"] == 25.0
    assert res_mg["markup_pct"] == 33.3
    assert res_mg["margin_pct"] == 25.0


def test_fix5_put_preparer_rejects_unknown_cost_key():
    prep_src = Path("src/api/routes/preparation.py").read_text(encoding="utf-8")
    assert "_SUSPICIOUS_COST_KEYS" in prep_src
    assert "status_code=422" in prep_src
    assert "buy_price_ht" in prep_src


def test_followups_dockerignore_and_trgm_migration():
    di = Path(".dockerignore").read_text(encoding="utf-8")
    assert "data/" in di and "!src/engine/agent/data/" in di
    mig = Path("alembic/versions/056_feed_search_trgm_indexes.py").read_text(encoding="utf-8")
    assert 'revision = "056_feed_search_trgm_indexes"' in mig
    assert 'down_revision = "055_tender_bdc_caution_cols"' in mig
    assert "CREATE EXTENSION IF NOT EXISTS pg_trgm" in mig
    assert "ix_tenders_title_trgm" in mig
    assert "ix_line_items_designation_trgm" in mig


def test_s2_feed_triage_fields_and_cctv_noise_removed():
    from src.api.schemas import TenderFeedItem

    for col in ("priority_tier", "attachment_available", "estimated_amount"):
        assert col in TenderFeedItem.model_fields

    cctv_yaml = Path("src/profiles/configs/cctv_security.yaml").read_text(encoding="utf-8")
    assert "Achat de matériel technique, de logiciels et de matériel informatique" not in cctv_yaml
    assert '"disque dur interne"' not in cctv_yaml
    assert '"pc portable"' in cctv_yaml


def test_s2_benchmark_dispersion_attachment_error_bdc_findings_and_quotes():
    from src.engine.v3.server_run import extract_early_findings
    from src.engine.v3.economics import compute_v3_economics_and_decision

    # BDC early findings fallback
    bdc_tender = SimpleNamespace(
        reference="205FCT-FSAC/2026",
        normalized_city="Casablanca",
        execution_location="Casablanca",
        line_items=[SimpleNamespace(designation="Switch")] * 16,
    )
    findings = extract_early_findings({"files_included": []}, tender=bdc_tender)
    labels = {f["label"] for f in findings}
    assert {"Référence", "Lignes BPDE", "Lieu d'exécution"}.issubset(labels)

    # Attachment error never empty after colon
    att_src = Path("src/api/routes/attachments.py").read_text(encoding="utf-8")
    assert "type(e).__name__" in att_src
    assert "Délai dépassé" in att_src

    # Award similarity extreme spread label
    sim_src = Path("src/engine/award_similarity.py").read_text(encoding="utf-8")
    assert "elif spread_ratio >= 5.0:" in sim_src
    assert "med_raw / 6.0" in sim_src

    # needs_quote consistency + same-city transport cap
    s1 = {"lines": [{"n": 1, "description": "Switch", "quantity": 4, "pack_unit": "U"}]}
    s2 = {
        "lines": [
            {
                "n": 1,
                "pu_ht_min": 3800,
                "pu_ht_likely": 4000,
                "pu_ht_max": 4200,
                "source": "ai_estimate",
                "confidence": "moyenne",
                "needs_quote": False,
            }
        ]
    }
    econ_local = compute_v3_economics_and_decision(
        tender=SimpleNamespace(
            title="Fourniture switch reseau",
            normalized_city="Casablanca",
            execution_location="Casablanca",
            line_items=[SimpleNamespace(designation="Switch", quantity=4, unit="U")],
        ),
        stage1=s1,
        stage2=s2,
        documentation={},
        procurement_compliance={},
        config={"company_city": "Casablanca", "transport_pct": 0.03, "transport_min_mad": 250.0},
    )
    # Must NOT claim needs_quote=False while listing it in critical_quotes_required!
    assert econ_local["line_costs"][0]["needs_quote"] is True
    assert len(econ_local["critical_quotes_required"]) == 1
    tr = next(c for c in econ_local["external_charges"] if c["category"] == "transport")
    assert tr["amount_ht"] <= 1200.0 and "locale" in tr["rationale"].lower()

